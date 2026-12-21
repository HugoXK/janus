"""Issue #460: an HMAC envelope carries a nonce and an expiry, and `accept` consumes it once.

The bundle path has had this since #22 (`janus.share.flow.accept`); the HMAC
path did not, so the same envelope verified as valid forever on every machine.
These tests pin the four things that make the fix real: the two fields are
inside the signature, acceptance is single use with one evidence row, denials
write nothing, and two concurrent accepts yield exactly one ``valid``.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from janus.share.bundle import APPROVAL_WINDOW
from janus.share.service import ShareService
from janus.share.signing import ShareSigner

runner = CliRunner()
NONCE = re.compile(r"[0-9a-z]{32}")
T0 = datetime(2025, 12, 1, tzinfo=timezone.utc)


def _seeded_store() -> JanusStore:
    store = JanusStore(":memory:")
    store.insert_observation(
        Observation(
            id="sec:seed",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="sec_edgar",
            published_at=T0,
            value={"close": 100.0},
            raw_hash="hash:sec:seed",
        )
    )
    return store


def _service(store: JanusStore | None = None, *, key_id: str = "bot-social"):
    store = store or _seeded_store()
    signer = ShareSigner("test-secret", key_id=key_id)
    return store, ShareService(store, signer), signer


def _approved(service: ShareService, signer: ShareSigner):
    request = service.request(
        kind="forecast",
        payload={"prediction_id": "p1", "probability": 0.7},
        as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
        snapshot_hash="snap-abc",
        requested_by="alice",
    )
    approved = service.approve(request.id, approver="bob")
    return request.id, dict(approved.envelope or {})


def _rows(store: JanusStore, sql: str, params: tuple = ()) -> list:
    return store.connection.execute(sql, params).fetchall()


def _expired_envelope(signer: ShareSigner, request_id: str) -> dict:
    """An envelope whose 24h approval window closed ten days ago."""

    approved_at = datetime.now(timezone.utc) - timedelta(days=10)
    return signer.build_envelope(
        kind="forecast",
        payload={"prediction_id": "p1", "probability": 0.7},
        as_of=approved_at - timedelta(hours=1),
        snapshot_hash="snap-abc",
        request_id=request_id,
        approved_by="bob",
        approved_at=approved_at,
    )


# --------------------------------------------------------------------------
# AC1: the signed body carries a nonce and an expiry
# --------------------------------------------------------------------------


def test_approved_envelope_carries_a_nonce_and_a_24h_expiry() -> None:
    _, service, signer = _service()
    request_id, envelope = _approved(service, signer)

    assert NONCE.fullmatch(envelope["nonce"]), envelope["nonce"]
    approved_at = datetime.fromisoformat(envelope["approval"]["approved_at"])
    expires_at = datetime.fromisoformat(envelope["expires_at"])
    assert expires_at == approved_at + APPROVAL_WINDOW
    assert expires_at > approved_at
    # Both new fields are inside the signature: the verifier reads them only
    # from the signed bytes, so a valid envelope has them in the body.
    assert signer.check(envelope, request_id=request_id).valid is True


def test_build_envelope_rejects_an_expiry_at_or_before_approval() -> None:
    _, service, signer = _service()
    request_id, envelope = _approved(service, signer)
    approved_at = envelope["approval"]["approved_at"]

    with pytest.raises(ValueError):
        signer.build_envelope(
            kind="forecast",
            payload={"prediction_id": "p1"},
            as_of=approved_at,
            snapshot_hash="snap-abc",
            request_id=request_id,
            approved_by="bob",
            approved_at=approved_at,
            expires_at=approved_at,
        )


def test_build_envelope_rejects_a_malformed_nonce() -> None:
    _, service, signer = _service()
    request_id, envelope = _approved(service, signer)

    for bad in ("short", "UPPERCASE" + "0" * 23, "0" * 31 + "/"):
        with pytest.raises(ValueError):
            signer.build_envelope(
                kind="forecast",
                payload={"prediction_id": "p1"},
                as_of=envelope["as_of"],
                snapshot_hash="snap-abc",
                request_id=request_id,
                approved_by="bob",
                approved_at=envelope["approval"]["approved_at"],
                nonce=bad,
            )


# --------------------------------------------------------------------------
# AC2: acceptance is single use, and the deny paths write nothing
# --------------------------------------------------------------------------


def test_accept_once_then_replayed_with_exactly_one_evidence_row() -> None:
    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)

    first = service.accept(envelope, request_id=request_id)
    second = service.accept(envelope, request_id=request_id)

    assert first.status == "valid"
    assert second.status == "replayed"
    assert len(_rows(store, "SELECT * FROM share_nonce")) == 1
    accepted = _rows(store, "SELECT request_id, detail FROM share_audit WHERE action = 'accepted'")
    assert len(accepted) == 1
    assert json.loads(accepted[0]["detail"]) == {"nonce": envelope["nonce"]}
    assert accepted[0]["request_id"] == request_id


def test_expired_envelope_is_refused_and_writes_nothing() -> None:
    store, service, signer = _service()
    request_id = "a" * 32
    envelope = _expired_envelope(signer, request_id)

    verdict = service.accept(envelope, request_id=request_id)

    assert verdict.status == "expired"
    assert _rows(store, "SELECT * FROM share_nonce") == []
    assert _rows(store, "SELECT * FROM share_audit WHERE action = 'accepted'") == []


def test_old_envelope_shape_is_malformed_and_writes_nothing() -> None:
    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)

    for field_name in ("nonce", "expires_at"):
        legacy = {key: value for key, value in envelope.items() if key != field_name}
        verdict = service.accept(legacy, request_id=request_id)
        assert verdict.status == "malformed", field_name
        assert verdict.reason
    assert _rows(store, "SELECT * FROM share_nonce") == []
    assert _rows(store, "SELECT * FROM share_audit WHERE action = 'accepted'") == []


def test_wrong_request_binding_is_not_accepted() -> None:
    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)

    verdict = service.accept(envelope, request_id="b" * 32)

    assert not verdict.valid
    assert _rows(store, "SELECT * FROM share_nonce") == []


@pytest.mark.parametrize("field_name", ["nonce", "expires_at"])
def test_editing_a_signed_field_invalidates_the_signature(field_name: str) -> None:
    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)
    tampered = dict(envelope)
    if field_name == "nonce":
        tampered["nonce"] = "c" * 32
    else:
        stamp = datetime.fromisoformat(envelope["expires_at"])
        tampered["expires_at"] = (stamp + timedelta(seconds=1)).isoformat()

    verdict = service.accept(tampered, request_id=request_id)

    assert verdict.status == "invalid_signature"
    assert _rows(store, "SELECT * FROM share_nonce") == []
    assert _rows(store, "SELECT * FROM share_audit WHERE action = 'accepted'") == []


def test_an_envelope_that_cannot_be_canonicalised_is_malformed() -> None:
    """``json.loads`` accepts ``NaN``; the acceptance path must not traceback."""

    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)
    poisoned = {**envelope, "payload": {"probability": float("nan")}}

    verdict = service.accept(poisoned, request_id=request_id)

    assert verdict.status == "malformed"
    assert _rows(store, "SELECT * FROM share_nonce") == []


def test_concurrent_accepts_yield_exactly_one_valid() -> None:
    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)

    workers = 4
    barrier = threading.Barrier(workers)
    statuses: list[str] = []
    lock = threading.Lock()

    def accept_once() -> None:
        barrier.wait()
        verdict = service.accept(envelope, request_id=request_id)
        with lock:
            statuses.append(verdict.status)

    threads = [threading.Thread(target=accept_once) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert statuses.count("valid") == 1, statuses
    assert statuses.count("replayed") == workers - 1, statuses
    assert len(_rows(store, "SELECT * FROM share_nonce")) == 1
    assert len(_rows(store, "SELECT * FROM share_audit WHERE action = 'accepted'")) == 1


def test_a_store_that_never_saw_the_request_still_refuses_a_replay() -> None:
    """The receiving side has no `share_request` row; the nonce row is the record."""

    _, sender_service, signer = _service()
    request_id, envelope = _approved(sender_service, signer)
    receiver = _seeded_store()
    receiver_service = ShareService(receiver, signer)

    assert receiver_service.accept(envelope, request_id=request_id).status == "valid"
    assert receiver_service.accept(envelope, request_id=request_id).status == "replayed"

    rows = _rows(receiver, "SELECT nonce, request_id FROM share_nonce")
    assert [(row["nonce"], row["request_id"]) for row in rows] == [
        (envelope["nonce"], request_id)
    ]
    # `share_audit.request_id` is a foreign key onto `share_request`, so an
    # `accepted` line is only writable where the request itself is known.
    assert _rows(receiver, "SELECT * FROM share_audit WHERE action = 'accepted'") == []


def test_nonce_rows_are_append_only() -> None:
    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)
    service.accept(envelope, request_id=request_id)

    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute("UPDATE share_nonce SET request_id = 'x'")
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute("DELETE FROM share_nonce")
    assert len(_rows(store, "SELECT * FROM share_nonce")) == 1


def test_revoked_accept_writes_nothing_and_unrevoked_accepts_once() -> None:
    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)
    nonce_before = _rows(store, "SELECT * FROM share_nonce")
    audit_before = _rows(store, "SELECT * FROM share_audit")

    verdict = service.accept(
        envelope, request_id=request_id, revoked_key_ids={"bot-social"}
    )
    assert verdict.status == "revoked"
    assert _rows(store, "SELECT * FROM share_nonce") == nonce_before
    assert _rows(store, "SELECT * FROM share_audit") == audit_before

    # The same envelope is still acceptable once when the key is not revoked.
    accepted = service.accept(envelope, request_id=request_id, revoked_key_ids=[])
    assert accepted.valid
    assert len(_rows(store, "SELECT * FROM share_nonce")) == 1
    replayed = service.accept(
        envelope, request_id=request_id, revoked_key_ids={"other-key"}
    )
    assert replayed.status == "replayed"
    assert len(_rows(store, "SELECT * FROM share_nonce")) == 1


def test_verify_still_does_not_consume() -> None:
    store, service, signer = _service()
    request_id, envelope = _approved(service, signer)

    assert service.verify(envelope, request_id=request_id) is True
    assert service.verify(envelope, request_id=request_id) is True
    assert _rows(store, "SELECT * FROM share_nonce") == []


# --------------------------------------------------------------------------
# AC3: the CLI consumes with the existing exit-code map
# --------------------------------------------------------------------------


def _cli_setup(tmp_path: Path) -> tuple[Path, str, Path]:
    db = tmp_path / "share.db"
    store = JanusStore(db)
    store.insert_observation(
        Observation(
            id="sec:seed",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="sec_edgar",
            published_at=T0,
            value={"close": 100.0},
            raw_hash="hash:sec:seed",
        )
    )
    signer = ShareSigner("test-secret", key_id="local")
    service = ShareService(store, signer)
    request_id, envelope = _approved(service, signer)
    envelope_path = tmp_path / "envelope.json"
    envelope_path.write_text(json.dumps(envelope), encoding="utf-8")
    store.close()
    return db, request_id, envelope_path


def test_share_accept_cli_exit_codes(tmp_path: Path) -> None:
    db, request_id, envelope_path = _cli_setup(tmp_path)
    env = {"JANUS_SHARE_SECRET": "test-secret"}
    args = ["share", "accept", str(envelope_path), "--request-id", request_id, "--db", str(db)]

    first = runner.invoke(app, args, env=env)
    second = runner.invoke(app, args, env=env)

    assert first.exit_code == 0, first.output
    assert "valid" in first.output
    assert second.exit_code == 4, second.output
    assert "replayed" in second.output


def test_share_accept_cli_refuses_an_expired_envelope(tmp_path: Path) -> None:
    db, request_id, _ = _cli_setup(tmp_path)
    signer = ShareSigner("test-secret", key_id="local")
    expired_path = tmp_path / "expired.json"
    expired_path.write_text(json.dumps(_expired_envelope(signer, request_id)), encoding="utf-8")

    result = runner.invoke(
        app,
        ["share", "accept", str(expired_path), "--request-id", request_id, "--db", str(db)],
        env={"JANUS_SHARE_SECRET": "test-secret"},
    )

    assert result.exit_code == 4, result.output
    assert "expired" in result.output


def test_share_verify_cli_keeps_its_pure_signature_output(tmp_path: Path) -> None:
    _, request_id, envelope_path = _cli_setup(tmp_path)

    result = runner.invoke(
        app,
        ["share", "verify", str(envelope_path), "--request-id", request_id],
        env={"JANUS_SHARE_SECRET": "test-secret"},
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "valid signature"


def _db_counts(db: Path) -> tuple[list, list]:
    connection = sqlite3.connect(db)
    try:
        nonce = connection.execute("SELECT * FROM share_nonce").fetchall()
        audit = connection.execute("SELECT * FROM share_audit").fetchall()
        return nonce, audit
    finally:
        connection.close()


def test_share_cli_revoked_key_id_exits_4_and_writes_nothing(tmp_path: Path) -> None:
    db, request_id, envelope_path = _cli_setup(tmp_path)
    env = {"JANUS_SHARE_SECRET": "test-secret"}
    revoked = tmp_path / "revoked.json"
    revoked.write_text(json.dumps(["local"]), encoding="utf-8")
    empty = tmp_path / "empty-revoked.json"
    empty.write_text("[]", encoding="utf-8")

    verify_args = ["share", "verify", str(envelope_path), "--request-id", request_id]
    no_flag = runner.invoke(app, verify_args, env=env)
    assert no_flag.exit_code == 0, no_flag.output
    assert no_flag.output.strip() == "valid signature"
    assert runner.invoke(
        app, [*verify_args, "--revoked", str(empty)], env=env
    ).output.strip() == "valid signature"
    revoked_verify = runner.invoke(
        app, [*verify_args, "--revoked", str(revoked)], env=env
    )
    assert revoked_verify.exit_code == 4, revoked_verify.output
    assert revoked_verify.output.strip() == "revoked"

    before = _db_counts(db)
    accept_args = [
        "share",
        "accept",
        str(envelope_path),
        "--request-id",
        request_id,
        "--db",
        str(db),
    ]
    refused = runner.invoke(
        app, [*accept_args, "--revoked", str(revoked)], env=env
    )
    assert refused.exit_code == 4, refused.output
    assert refused.output.startswith("revoked: ")
    assert "is revoked" in refused.output
    assert _db_counts(db) == before

    accepted = runner.invoke(app, [*accept_args, "--revoked", str(empty)], env=env)
    assert accepted.exit_code == 0, accepted.output
    assert accepted.output.startswith("valid")
    replayed = runner.invoke(
        app, [*accept_args, "--revoked", str(empty)], env=env
    )
    assert replayed.exit_code == 4, replayed.output
    assert replayed.output.startswith("replayed")


def test_share_cli_bad_revoked_files_exit_2_without_consuming(tmp_path: Path) -> None:
    db, request_id, envelope_path = _cli_setup(tmp_path)
    env = {"JANUS_SHARE_SECRET": "test-secret"}
    bad_contents = {
        "bad-json.json": "{not json",
        "not-array.json": '{"key": "local"}',
        "not-strings.json": "[1, 2]",
        "empty-string.json": '[""]',
        "string.json": '"local"',
        "oversized.json": "[" + " " * (1024 * 1024) + "]",
    }
    cases = [tmp_path / "missing.json"]
    for name, content in bad_contents.items():
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        cases.append(path)
    before = _db_counts(db)
    for path in cases:
        verify = runner.invoke(
            app,
            [
                "share",
                "verify",
                str(envelope_path),
                "--request-id",
                request_id,
                "--revoked",
                str(path),
            ],
            env=env,
        )
        assert verify.exit_code == 2, (path, verify.output)
        accept = runner.invoke(
            app,
            [
                "share",
                "accept",
                str(envelope_path),
                "--request-id",
                request_id,
                "--db",
                str(db),
                "--revoked",
                str(path),
            ],
            env=env,
        )
        assert accept.exit_code == 2, (path, accept.output)
        assert _db_counts(db) == before


def test_share_cli_revoked_file_at_the_cap_still_parses(tmp_path: Path) -> None:
    _db, request_id, envelope_path = _cli_setup(tmp_path)
    env = {"JANUS_SHARE_SECRET": "test-secret"}
    content = json.dumps(["local"])
    revoked = tmp_path / "revoked-cap.json"
    revoked.write_text(content + " " * (1024 * 1024 - len(content)), encoding="utf-8")
    assert revoked.stat().st_size == 1024 * 1024
    verify = runner.invoke(
        app,
        [
            "share",
            "verify",
            str(envelope_path),
            "--request-id",
            request_id,
            "--revoked",
            str(revoked),
        ],
        env=env,
    )
    assert verify.exit_code == 4, verify.output
    assert verify.output.strip() == "revoked"
