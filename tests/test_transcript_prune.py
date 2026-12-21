from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.transcripts import TranscriptFormatError, TranscriptStore
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from tests.test_transcripts import T0, _payload

CUT = T0 + timedelta(days=1)
runner = CliRunner()


def _add(calls, *, at=T0, seen=T0, source="manual", entity="ACME"):
    payload = _payload(published_at=at)
    payload.update(source=source, entity_id=entity)
    return calls.import_call(payload, observed_at=seen)


def _counts(conn) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    return {n: conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0]  # noqa: S608
            for n in names}


def test_prune_scope_clocks_and_validation() -> None:
    calls = TranscriptStore(JanusStore(":memory:"))
    old = _add(calls, source="old")
    other = _add(calls, entity="OTHER", source="other-old")
    kept = [_add(calls, at=CUT, source="at-published"),
            _add(calls, seen=CUT, source="at-observed"),
            _add(calls, at=CUT + timedelta(hours=1), source="late-published"),
            _add(calls, seen=CUT + timedelta(hours=1), source="late-observed")]
    result = calls.prune(before=CUT, entity_id="ACME")
    assert (result["entity_id"], result["transcripts"], result["turns"]) == ("ACME", 1, 3)
    with pytest.raises(KeyError):
        calls.get_call(old.id)
    assert [len(calls.get_call(c.id).turns) for c in kept + [other]] == [3, 3, 3, 3, 3]
    assert calls.prune(before=CUT)["transcripts"] == 1
    for bad in (datetime(2026, 2, 1), "2026-02-01T00:00:00+00:00"):
        with pytest.raises(TranscriptFormatError):
            calls.prune(before=bad)  # type: ignore[arg-type]
    for blank in ("", "   ", 7):
        with pytest.raises(TranscriptFormatError):
            calls.prune(before=CUT, entity_id=blank)  # type: ignore[arg-type]


def test_dry_run_matches_real_and_cascade_leaves_other_tables_alone() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(Observation(
        id="obs-1", entity_id="ACME", kind=ObservationKind.price, source="manual",
        published_at=T0, value={"close": 100.0}, raw_hash="h"))
    calls = TranscriptStore(store)
    _add(calls, source="old")
    _add(calls, seen=CUT, source="kept")
    before = _counts(store.connection)
    dry = calls.prune(before=CUT, dry_run=True)
    assert dry == {"before": CUT.isoformat(), "entity_id": None, "dry_run": True,
                   "transcripts": 1, "turns": 3}
    assert _counts(store.connection) == before
    assert calls.prune(before=CUT) == {**dry, "dry_run": False}
    after = _counts(store.connection)
    assert after == {**before, "transcript": 1, "transcript_turn": 3}
    assert not store.connection.execute(
        "SELECT 1 FROM transcript_turn "
        "WHERE transcript_id NOT IN (SELECT id FROM transcript)"
    ).fetchall()
    turns = calls.turns("ACME", as_of=CUT + timedelta(days=2))
    assert [turn.speaker for turn in turns] == ["CEO", "CFO", "Analyst A"]


def test_reimport_after_prune_gets_new_observed_at_and_second_prune_is_noop() -> None:
    calls = TranscriptStore(JanusStore(":memory:"))
    payload = _payload(published_at=T0)
    first = calls.import_call(payload, observed_at=T0)
    assert calls.prune(before=CUT)["transcripts"] == 1
    with pytest.raises(KeyError):
        calls.get_call(first.id)
    second = calls.import_call(payload, observed_at=CUT + timedelta(hours=2))
    assert second.observed_at == CUT + timedelta(hours=2) != first.observed_at
    observed = calls.turns("ACME", as_of=CUT + timedelta(days=2), mode="observed")
    assert [turn.speaker for turn in observed] == ["CEO", "CFO", "Analyst A"]
    again = calls.prune(before=CUT)
    assert (again["transcripts"], again["turns"]) == (0, 0)


def test_cli_prune_rejects_bad_input_and_reports_json_text_and_empty(tmp_path) -> None:
    db = tmp_path / "janus.db"
    for args in (["--before", "2026-02-01T00:00:00"], ["--before", "not-a-timestamp"],
                 ["--before", CUT.isoformat(), "--entity", "   "]):
        bad = runner.invoke(app, ["transcript", "prune", *args, "--db", str(db)])
        assert bad.exit_code == 2, (args, bad.output)
    store = JanusStore(str(db))
    calls = TranscriptStore(store)
    _add(calls, source="old-a")
    _add(calls, entity="OTHER", source="old-b")
    _add(calls, seen=CUT, source="kept")
    store.close()
    conn = sqlite3.connect(db)
    before = _counts(conn)
    conn.close()
    base = ["transcript", "prune", "--db", str(db), "--before", CUT.isoformat()]
    dry = runner.invoke(app, [*base, "--dry-run", "--json"])
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.output) == {"before": CUT.isoformat(), "entity_id": None,
                                     "dry_run": True, "transcripts": 2, "turns": 6}
    conn = sqlite3.connect(db)
    assert _counts(conn) == before
    conn.close()
    dry_text = runner.invoke(app, [*base, "--dry-run"])
    assert dry_text.exit_code == 0, dry_text.output
    assert "dry-run" in dry_text.output and "nothing written" in dry_text.output
    assert "transcripts=2" in dry_text.output and "turns=6" in dry_text.output
    scoped = runner.invoke(app, [*base, "--entity", "ACME", "--json"])
    assert scoped.exit_code == 0, scoped.output
    payload = json.loads(scoped.output)
    assert payload == {"before": CUT.isoformat(), "entity_id": "ACME",
                       "dry_run": False, "transcripts": 1, "turns": 3}
    real = runner.invoke(app, base)
    assert real.exit_code == 0, real.output
    assert "transcripts=1" in real.output and "turns=3" in real.output
    empty = runner.invoke(app, [*base, "--json"])
    assert empty.exit_code == 0, empty.output
    data = json.loads(empty.output)
    assert data["dry_run"] is False and (data["transcripts"], data["turns"]) == (0, 0)
