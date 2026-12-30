from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.blob import LocalBlobStore
from janus.data.transcripts import (
    TranscriptConflictError,
    TranscriptFormatError,
    TranscriptNotFoundError,
    TranscriptStore,
    parse_transcript,
)
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
DOC_A = b'{"document": "raw source bytes A"}\n'
DOC_B = b'{"document": "raw source bytes B"}\n'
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

    def __init__(self, real, other_store, payload, other_blob_hash=None):
        self._real = real
        self._other_store = other_store
        self._payload = payload
        self._other_blob_hash = other_blob_hash
        self._armed = True

    def execute(self, sql, params=()):
        if self._armed and sql.lstrip().upper().startswith("INSERT INTO TRANSCRIPT"):
            self._armed = False
            TranscriptStore(self._other_store).import_call(
                self._payload, blob_hash=self._other_blob_hash
            )
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _OtherWriterStore:
    def __init__(self, store, other_store, payload, other_blob_hash=None):
        self._store = store
        self.connection = _OtherWriterConnection(
            store.connection, other_store, payload, other_blob_hash
        )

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


def test_parse_transcript_accepts_validated_blob_hash() -> None:
    digest = hashlib.sha256(DOC_A).hexdigest()
    default = parse_transcript(_payload())
    assert default.blob_hash == default.payload_hash
    stored = parse_transcript(_payload(), blob_hash=digest)
    assert (stored.blob_hash, stored.payload_hash, stored.id) == (
        digest, default.payload_hash, default.id
    )
    for bad in ("ABC" + "0" * 61, "0" * 63, "g" * 64, ""):
        with pytest.raises(TranscriptFormatError, match="blob_hash") as excinfo:
            parse_transcript(_payload(), blob_hash=bad)
        if bad:
            assert bad[:8] in str(excinfo.value)


def test_import_call_checks_blob_hash_idempotency_and_conflict() -> None:
    store = JanusStore(":memory:")
    calls = TranscriptStore(store)
    digest_a = hashlib.sha256(DOC_A).hexdigest()
    digest_b = hashlib.sha256(DOC_B).hexdigest()
    first = calls.import_call(_payload(), observed_at=T0, blob_hash=digest_a)
    same = calls.import_call(
        _payload(), observed_at=T0 + timedelta(hours=1), blob_hash=digest_a
    )
    assert same.blob_hash == digest_a and same.observed_at == first.observed_at == T0
    with pytest.raises(TranscriptConflictError) as excinfo:
        calls.import_call(_payload(), blob_hash=digest_b)
    message = str(excinfo.value)
    assert first.id in message and digest_a in message and digest_b in message
    assert calls.get_call(first.id).blob_hash == digest_a
    assert store.connection.execute("SELECT COUNT(*) FROM transcript").fetchone()[0] == 1

    defaults = TranscriptStore(JanusStore(":memory:"))
    default = defaults.import_call(_payload(), observed_at=T0)
    again = defaults.import_call(_payload(), observed_at=T0 + timedelta(hours=1))
    assert again.blob_hash == again.payload_hash == default.blob_hash
    assert again.observed_at == T0
    with pytest.raises(TranscriptConflictError):
        defaults.import_call(_payload(), blob_hash=digest_a)


def test_import_call_detects_blob_hash_mismatch_from_concurrent_insert(tmp_path) -> None:
    db = tmp_path / "janus.db"
    mine, other = JanusStore(db), JanusStore(db)
    payload = _payload()
    digest_a, digest_b = (hashlib.sha256(d).hexdigest() for d in (DOC_A, DOC_B))
    racing = _OtherWriterStore(mine, other, payload, other_blob_hash=digest_b)
    with pytest.raises(TranscriptConflictError) as excinfo:
        TranscriptStore(racing).import_call(payload, blob_hash=digest_a)
    assert digest_a in str(excinfo.value) and digest_b in str(excinfo.value)
    stored = TranscriptStore(mine).get_call(parse_transcript(payload).id)
    assert stored.blob_hash == digest_b
    assert mine.connection.execute("SELECT COUNT(*) FROM transcript").fetchone()[0] == 1


def test_gc_keeps_blob_referenced_only_by_transcript(tmp_path) -> None:
    store = LocalBlobStore(tmp_path / "blobs")
    janus = JanusStore(":memory:")
    doc_digest = store.put(DOC_A)
    orphan = store.put(b"orphan payload")
    obs_hash = "b" * 64
    janus.insert_observation(Observation(
        id="obs-1", entity_id="ACME", kind=ObservationKind.news, source="manual",
        published_at=T0, value={"title": "t"}, raw_hash=obs_hash,
    ))
    TranscriptStore(janus).import_call(_payload(), blob_hash=doc_digest)
    assert store.referenced_digests(janus) == {obs_hash, doc_digest}

    result = store.gc(janus, grace=timedelta(0))

    assert (result.scanned, result.kept, result.deleted) == (2, 1, 1)
    assert store.path(doc_digest).exists()
    assert not store.path(orphan).exists()


def test_transcript_cli_document_stores_blob_and_handles_conflicts(tmp_path) -> None:
    source = tmp_path / "call.json"
    payload = _payload()
    source.write_text(json.dumps(payload), encoding="utf-8")
    doc = tmp_path / "raw-document.pdf"
    doc.write_bytes(DOC_A)
    digest_a = hashlib.sha256(DOC_A).hexdigest()
    root, db = tmp_path / "blobs", tmp_path / "janus.db"
    args = [
        "transcript", "import", str(source), "--document", str(doc),
        "--blob-root", str(root), "--db", str(db), "--json",
    ]

    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    out = json.loads(first.output)
    assert out["blob_hash"] == digest_a
    assert out["payload_hash"] == parse_transcript(payload).payload_hash
    assert out["id"] == out["payload_hash"]
    assert out["blob_hash"] != out["payload_hash"]
    store = JanusStore(db)
    assert TranscriptStore(store).get_call(out["id"]).blob_hash == digest_a
    assert LocalBlobStore(root).get(digest_a) == DOC_A

    again = runner.invoke(app, args)
    assert again.exit_code == 0, again.output
    assert json.loads(again.output)["observed_at"] == out["observed_at"]
    assert store.connection.execute("SELECT COUNT(*) FROM transcript").fetchone()[0] == 1
    assert LocalBlobStore(root).iter_digests() == [digest_a]

    copy = tmp_path / "copy.pdf"
    copy.write_bytes(DOC_A)
    copied = runner.invoke(app, [str(copy) if a == str(doc) else a for a in args])
    assert copied.exit_code == 0, copied.output
    assert LocalBlobStore(root).iter_digests() == [digest_a]

    other_doc = tmp_path / "changed.pdf"
    other_doc.write_bytes(DOC_B)
    digest_b = hashlib.sha256(DOC_B).hexdigest()
    conflict = runner.invoke(app, [str(other_doc) if a == str(doc) else a for a in args])
    assert conflict.exit_code == 2, conflict.output
    assert out["id"] in conflict.output
    assert digest_a in conflict.output and digest_b in conflict.output
    assert TranscriptStore(JanusStore(db)).get_call(out["id"]).blob_hash == digest_a
    assert LocalBlobStore(root).get(digest_a) == DOC_A
    assert LocalBlobStore(root).iter_digests() == [digest_a]

    plain_root, plain_db = tmp_path / "plain-blobs", tmp_path / "plain.db"
    plain = runner.invoke(
        app,
        [
            "transcript", "import", str(source), "--blob-root", str(plain_root),
            "--db", str(plain_db), "--json",
        ],
    )
    assert plain.exit_code == 0, plain.output
    plain_out = json.loads(plain.output)
    assert plain_out["blob_hash"] == plain_out["payload_hash"]
    assert not plain_root.exists()


@pytest.mark.parametrize("kind", ["missing", "directory", "zero", "empty", "bad-root"])
def test_transcript_cli_document_errors_exit_two_and_write_nothing(tmp_path, kind) -> None:
    source = tmp_path / "call.json"
    source.write_text(json.dumps(_payload()), encoding="utf-8")
    root, db = tmp_path / "blobs", tmp_path / "janus.db"
    doc_file = tmp_path / "raw.bin"
    doc_file.write_bytes(DOC_A)
    if kind == "missing":
        doc = str(tmp_path / "nope.pdf")
    elif kind == "directory":
        doc = str(tmp_path)
    elif kind == "zero":
        empty = tmp_path / "empty.bin"
        empty.write_bytes(b"")
        doc = str(empty)
    elif kind == "empty":
        doc = ""
    else:
        doc = str(doc_file)

    result = runner.invoke(
        app,
        [
            "transcript", "import", str(source), "--document", doc,
            "--blob-root", "" if kind == "bad-root" else str(root),
            "--db", str(db), "--json",
        ],
    )

    assert result.exit_code == 2, result.output
    assert ("--blob-root" if kind == "bad-root" else "--document") in result.output
    if db.exists():
        store = JanusStore(db)
        assert store.connection.execute("SELECT COUNT(*) FROM transcript").fetchone()[0] == 0
    assert not root.exists() or LocalBlobStore(root).metrics()["blobs"] == 0
