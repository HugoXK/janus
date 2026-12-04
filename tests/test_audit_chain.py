from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.ledger import PredictionLedger
from janus.memory.audit import (
    AuditChain,
    AuditError,
    AuditExportError,
    ChainGapError,
    CheckpointMismatchError,
    EntryHashError,
    SourceDriftError,
    SourceMissingError,
    UnchainedRowError,
    UnsupportedChainVersionError,
)
from janus.memory.models import Prediction
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _thesis(store: JanusStore):
    return ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME holds its trend.",
        horizon="1M",
        as_of=T0,
    )


def _prediction(store: JanusStore):
    ledger = PredictionLedger(store)
    prediction = ledger.record(
        thesis_id=_thesis(store).id,
        target="direction",
        horizon="1M",
        as_of=T0,
        model_version="baseline-0.1",
        features_hash="abc",
        probability=0.7,
    )
    return ledger, prediction


def _drop_guard(store: JanusStore) -> None:
    store.connection.execute("DROP TRIGGER audit_entry_no_update")
    store.connection.execute("DROP TRIGGER audit_entry_no_delete")


def test_ledger_records_prediction_and_outcome_in_the_chain() -> None:
    store = JanusStore(":memory:")
    ledger, prediction = _prediction(store)
    ledger.settle(
        prediction.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=T0 + timedelta(days=30),
        score=1.0,
    )

    chain = AuditChain(store)
    entries = chain.entries()
    assert [entry.kind for entry in entries] == ["prediction", "outcome"]
    assert entries[0].ref_id == prediction.id
    assert entries[1].payload["prediction_id"] == prediction.id
    assert entries[0].prev_hash == AuditChain.GENESIS
    assert entries[1].prev_hash == entries[0].entry_hash

    report = chain.verify()
    assert report.count == 2
    assert report.head_hash == entries[-1].entry_hash


def test_identical_events_hash_identically_and_order_is_by_seq() -> None:
    payload = {"entity_id": "ACME", "value": 1.5}

    first = AuditChain(JanusStore(":memory:"))
    first.append("share", "bundle-1", payload, recorded_at=T0)
    second = AuditChain(JanusStore(":memory:"))
    second.append("share", "bundle-1", payload, recorded_at=T0)

    assert first.head().head_hash == second.head().head_hash

    # Later events may carry an earlier recorded_at; ordering stays by seq.
    first.append("override", "bundle-1", {"reason": "manual"}, recorded_at=T0 - timedelta(days=1))
    assert [entry.seq for entry in first.entries()] == [1, 2]
    assert [entry.kind for entry in first.entries()] == ["share", "override"]


def test_rewritten_entry_is_detected() -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    chain.append("share", "bundle-1", {"rows": 1}, recorded_at=T0)
    chain.append("share", "bundle-2", {"rows": 2}, recorded_at=T0 + timedelta(minutes=1))

    _drop_guard(store)
    store.connection.execute(
        "UPDATE audit_entry SET payload = ? WHERE seq = 1",
        ('{"rows":99}',),
    )
    store.connection.commit()

    with pytest.raises(EntryHashError):
        chain.verify()


def test_deleted_entry_is_detected_as_a_gap() -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    for index in range(3):
        chain.append("override", f"p-{index}", {"index": index}, recorded_at=T0)

    _drop_guard(store)
    store.connection.execute("DELETE FROM audit_entry WHERE seq = 2")
    store.connection.commit()

    with pytest.raises(ChainGapError):
        chain.verify()


def test_checkpoint_detects_a_truncated_tail() -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    chain.append("share", "bundle-1", {"rows": 1}, recorded_at=T0)
    chain.append("share", "bundle-2", {"rows": 2}, recorded_at=T0 + timedelta(minutes=1))
    checkpoint = chain.checkpoint()

    _drop_guard(store)
    store.connection.execute("DELETE FROM audit_entry WHERE seq = 2")
    store.connection.commit()

    # Without an external checkpoint a truncated tail looks valid.
    chain.verify()
    with pytest.raises(CheckpointMismatchError):
        chain.verify(checkpoint=checkpoint)


def test_direct_mutation_is_blocked_by_append_only_triggers() -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    chain.append("share", "bundle-1", {"rows": 1}, recorded_at=T0)

    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute("UPDATE audit_entry SET payload = '{}' WHERE seq = 1")
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute("DELETE FROM audit_entry WHERE seq = 1")


def test_rewritten_source_row_is_detected() -> None:
    store = JanusStore(":memory:")
    ledger, prediction = _prediction(store)
    store.connection.execute(
        "UPDATE prediction SET probability = 0.99 WHERE id = ?", (prediction.id,)
    )
    store.connection.commit()

    with pytest.raises(SourceDriftError):
        AuditChain(store).verify()


def test_deleted_source_row_is_detected() -> None:
    store = JanusStore(":memory:")
    ledger, prediction = _prediction(store)
    outcome = ledger.settle(
        prediction.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=T0 + timedelta(days=30),
    )
    store.connection.execute("DELETE FROM outcome WHERE id = ?", (outcome.id,))
    store.connection.commit()

    with pytest.raises(SourceMissingError):
        AuditChain(store).verify()


def test_as_of_returns_a_verified_prefix() -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    chain.append("share", "b-1", {"n": 1}, recorded_at=T0)
    chain.append("share", "b-2", {"n": 2}, recorded_at=T0 + timedelta(hours=1))
    chain.append("share", "b-3", {"n": 3}, recorded_at=T0 + timedelta(hours=2))

    prefix = chain.entries(as_of=T0 + timedelta(hours=1))
    assert [entry.ref_id for entry in prefix] == ["b-1", "b-2"]
    checkpoint = chain.checkpoint(as_of=T0 + timedelta(hours=1))
    assert checkpoint.count == 2
    assert checkpoint.head_seq == 2


def test_export_round_trip_and_tamper_detection(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _, prediction = _prediction(store)
    chain.record_share("bundle-1", {"prediction_id": prediction.id}, recorded_at=T0)
    chain.record_override(
        prediction.id, {"reason": "manual review", "actor": "owner"}, recorded_at=T0
    )

    target = tmp_path / "audit.json"
    chain.export(target)
    payload = json.loads(target.read_text())
    assert payload["version"] == AuditChain.AUDIT_VERSION
    assert payload["checkpoint"]["count"] == len(chain.entries())
    assert [entry["kind"] for entry in payload["entries"]] == [
        "prediction",
        "share",
        "override",
    ]

    report = AuditChain.verify_export(target)
    assert report.count == 3

    payload["entries"].pop()
    target.write_text(json.dumps(payload))
    with pytest.raises(CheckpointMismatchError):
        AuditChain.verify_export(target)


def test_cli_verify_and_export(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = JanusStore(db)
    _prediction(store)
    store.close()

    runner = CliRunner()
    verify = runner.invoke(app, ["audit", "verify", "--db", str(db)])
    assert verify.exit_code == 0, verify.output
    assert "audit chain OK" in verify.output

    out = tmp_path / "audit.json"
    export = runner.invoke(app, ["audit", "export", "--out", str(out), "--db", str(db)])
    assert export.exit_code == 0, export.output
    assert out.exists()

    broken = runner.invoke(
        app, ["audit", "verify", "--db", str(db), "--checkpoint", str(out)]
    )
    assert broken.exit_code == 0, broken.output


def test_unknown_kind_is_rejected() -> None:
    chain = AuditChain(JanusStore(":memory:"))
    with pytest.raises(ValueError):
        chain.append("advice", "x", {})
    assert issubclass(ChainGapError, AuditError)


def test_rewritten_settlement_pointer_is_detected() -> None:
    store = JanusStore(":memory:")
    ledger, prediction = _prediction(store)
    ledger.settle(
        prediction.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=T0 + timedelta(days=30),
    )
    store.connection.execute(
        "UPDATE prediction SET outcome_id = 'not-the-outcome' WHERE id = ?",
        (prediction.id,),
    )
    store.connection.commit()

    with pytest.raises(SourceDriftError):
        AuditChain(store).verify()


def test_failed_append_rolls_back_the_prediction(monkeypatch) -> None:
    store = JanusStore(":memory:")
    ledger, prediction = _prediction(store)

    def boom(*args, **kwargs):
        raise RuntimeError("crash before audit append")

    monkeypatch.setattr(ledger.audit, "append", boom)
    with pytest.raises(RuntimeError):
        ledger.record(
            thesis_id=_thesis(store).id,
            target="direction",
            horizon="1M",
            as_of=T0,
            model_version="baseline-0.1",
            features_hash="def",
            probability=0.5,
        )

    count = store.connection.execute("SELECT COUNT(*) FROM prediction").fetchone()[0]
    assert count == 1  # only the prediction recorded before the failing call
    entries = store.connection.execute("SELECT COUNT(*) FROM audit_entry").fetchone()[0]
    assert entries == 1


def test_failed_outcome_append_rolls_back_outcome_and_pointer(monkeypatch) -> None:
    store = JanusStore(":memory:")
    ledger, prediction = _prediction(store)

    def boom(*args, **kwargs):
        raise RuntimeError("crash before outcome audit append")

    monkeypatch.setattr(ledger.audit, "append", boom)
    with pytest.raises(RuntimeError):
        ledger.settle(
            prediction.id,
            realized_value={"direction": "up"},
            source="test",
            realized_at=T0 + timedelta(days=30),
        )

    assert store.connection.execute("SELECT COUNT(*) FROM outcome").fetchone()[0] == 0
    assert store.get_prediction(prediction.id).outcome_id is None
    assert len(ledger.audit.entries()) == 1


def test_backdated_entry_exports_a_verifiable_prefix(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    chain.append("share", "b-1", {"n": 1}, recorded_at=T0)
    chain.append("share", "b-2", {"n": 2}, recorded_at=T0 - timedelta(days=1))

    target = tmp_path / "backdated.json"
    checkpoint = chain.export(target, as_of=T0 + timedelta(hours=1))
    assert checkpoint.count == 2
    report = AuditChain.verify_export(target)
    assert report.count == 2
    assert [entry.seq for entry in chain.entries(as_of=T0 + timedelta(hours=1))] == [
        1,
        2,
    ]


def test_require_complete_flags_an_unchained_row() -> None:
    store = JanusStore(":memory:")
    ledger, prediction = _prediction(store)
    store.insert_prediction(
        Prediction(
            id="manual-row",
            thesis_id=prediction.thesis_id,
            target="direction",
            horizon="1M",
            model_version="baseline-0.1",
            features_hash="manual",
            as_of=T0,
        )
    )

    ledger.audit.verify()  # chain itself is intact
    with pytest.raises(UnchainedRowError):
        ledger.audit.verify(require_complete=True)


def test_verify_export_rejects_malformed_files(tmp_path: Path) -> None:
    target = tmp_path / "bad.json"
    target.write_text("{not json")
    with pytest.raises(AuditExportError):
        AuditChain.verify_export(target)

    target.write_text(json.dumps({"version": 1, "entries": [{"seq": "x"}]}))
    with pytest.raises(AuditExportError):
        AuditChain.verify_export(target)


def test_verify_export_rejects_a_truncated_file(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _prediction(store)
    target = tmp_path / "audit.json"
    chain.export(target)
    body = target.read_text()
    target.write_text(body[: len(body) // 2])

    with pytest.raises(AuditExportError):
        AuditChain.verify_export(target)


def test_verify_export_caps_the_file_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import janus.memory.audit as audit_module

    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _prediction(store)
    target = tmp_path / "audit.json"
    chain.export(target)
    monkeypatch.setattr(audit_module, "MAX_EXPORT_BYTES", 16)

    with pytest.raises(AuditExportError, match="cap"):
        AuditChain.verify_export(target)


def test_verify_export_rejects_an_unknown_chain_format(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _prediction(store)
    target = tmp_path / "audit.json"
    chain.export(target)
    payload = json.loads(target.read_text())
    payload["chain_format_version"] = AuditChain.CHAIN_FORMAT_VERSION + 1
    target.write_text(json.dumps(payload))

    with pytest.raises(UnsupportedChainVersionError):
        AuditChain.verify_export(target)


def test_verify_rejects_a_store_written_with_other_framing(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _prediction(store)
    store.connection.execute(
        "UPDATE audit_meta SET value = ? WHERE key = ?",
        (str(AuditChain.CHAIN_FORMAT_VERSION + 1), "chain_format_version"),
    )
    store.connection.commit()

    # The rows still hash correctly under the current framing; only the marker
    # differs. A framing change must not be reported as tampering.
    with pytest.raises(UnsupportedChainVersionError):
        chain.verify()
    with pytest.raises(UnsupportedChainVersionError):
        chain.export(tmp_path / "audit.json")


def test_checkpoint_refuses_a_store_written_with_other_framing(tmp_path: Path) -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _prediction(store)
    store.connection.execute(
        "UPDATE audit_meta SET value = ? WHERE key = ?",
        (str(AuditChain.CHAIN_FORMAT_VERSION + 1), "chain_format_version"),
    )
    store.connection.commit()

    # verify() and export() already refused (covered above); checkpoint() is the
    # third read path and the one a monitoring probe publishes, so it has to
    # refuse the same store the same way. head() forwards to checkpoint().
    with pytest.raises(UnsupportedChainVersionError):
        chain.checkpoint()
    with pytest.raises(UnsupportedChainVersionError):
        chain.head()


def test_checkpoint_on_the_current_framing_is_unchanged() -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _prediction(store)

    entries = chain.entries()
    assert entries, "the fixture must have chained at least one entry"
    checkpoint = chain.checkpoint()
    assert checkpoint.count == len(entries)
    assert checkpoint.head_seq == entries[-1].seq
    assert checkpoint.head_hash == entries[-1].entry_hash
    assert chain.head() == checkpoint
    # Same JSON as before the guard moved in: the check refuses a foreign
    # framing, it does not change what a current-format checkpoint reports.
    assert checkpoint.as_dict() == {
        "count": len(entries),
        "head_seq": entries[-1].seq,
        "head_hash": entries[-1].entry_hash,
    }


def test_append_checks_the_chain_version_under_the_write_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _prediction(store)

    seen: dict[str, bool] = {}
    original = chain._require_supported_chain

    def recording() -> None:
        # "Checked under the same lock that writes", observed directly instead
        # of inferred from timing: at guard time the write transaction is open.
        seen["in_transaction"] = store.connection.in_transaction
        original()

    monkeypatch.setattr(chain, "_require_supported_chain", recording)
    chain.append("share", "bundle-1", {"note": "checked under the write lock"})

    assert seen["in_transaction"] is True


def test_append_leaves_no_transaction_open_when_the_guard_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = JanusStore(":memory:")
    chain = AuditChain(store)
    _prediction(store)

    def refusing() -> None:
        raise UnsupportedChainVersionError(99, chain.CHAIN_FORMAT_VERSION)

    monkeypatch.setattr(chain, "_require_supported_chain", refusing)
    with pytest.raises(UnsupportedChainVersionError):
        chain.append("share", "bundle-1", {})

    assert store.connection.in_transaction is False


def test_a_payload_that_no_longer_decrypts_is_a_reported_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    master = b"m" * 32
    db = tmp_path / "janus.db"
    store = JanusStore(db, master_key=master)
    _prediction(store)  # one sealed, chained prediction
    thesis = _thesis(store)
    store.insert_prediction(  # a legacy row that was never chained
        Prediction(
            id="legacy-prediction",
            thesis_id=thesis.id,
            target="legacy target",
            horizon="1M",
            probability=0.4,
            model_version="baseline-0.1",
            features_hash="def",
            created_at=T0,
            as_of=T0,
        )
    )
    _drop_guard(store)  # the append-only triggers protect the store, not this edit
    store.close()

    connection = sqlite3.connect(db)
    seq, payload = connection.execute(
        "SELECT seq, payload FROM audit_entry WHERE kind = 'prediction' ORDER BY seq"
    ).fetchone()
    parsed = json.loads(payload)
    prefix, key_id, nonce, sealed = parsed["target"].split(".")
    parsed["target"] = ".".join(
        [prefix, key_id, nonce, ("A" if sealed[0] != "A" else "B") + sealed[1:]]
    )
    connection.execute(
        "UPDATE audit_entry SET payload = ? WHERE seq = ?", (json.dumps(parsed), seq)
    )
    # A pre-index store: the backfill rebuilds the event index, and rebuilding
    # it is what reads the sealed payload.
    connection.execute("DELETE FROM audit_meta WHERE key = 'event_index_version'")
    connection.commit()
    before_entries = connection.execute("SELECT COUNT(*) FROM audit_entry").fetchone()[0]
    connection.close()

    monkeypatch.setenv("JANUS_DB", str(db))
    monkeypatch.setenv("JANUS_MASTER_KEY", base64.b64encode(master).decode("ascii"))
    result = CliRunner().invoke(app, ["audit", "backfill"])
    combined = result.output + getattr(result, "stderr", "")

    assert result.exit_code == 1
    assert combined.strip().startswith("audit backfill FAILED:"), combined
    assert "Traceback" not in combined
    assert "CiphertextInvalidError" not in combined

    connection = sqlite3.connect(db)
    try:
        assert (
            connection.execute("SELECT COUNT(*) FROM audit_entry").fetchone()[0]
            == before_entries
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM audit_meta WHERE key = 'event_index_version'"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM audit_meta WHERE key = 'backfill_started_at'"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()
