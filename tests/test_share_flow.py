"""Approval gate and JSONL audit for signed share bundles (#22).

The crypto is pinned in ``tests/test_share_bundle.py`` and
``tests/test_share_keys.py``; this file pins the gate: a request only becomes a
bundle through ``approved``, a rejection leaves no artifact, verification
refuses an unapproved or expired request, and the audit log is the replay store.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import base64

from janus.share import flow as flow_module
from janus.share.audit import AuditLog, split_nul_splice
from janus.share.bundle import BundleRequest, canonical_bytes
from janus.share.flow import (
    accept,
    approve as _flow_approve,
    reject,
    request_share,
    sign_approved,
)
from janus.share.keys import Identity
from janus.share.signing import SignedBundle, sign_bundle, verify_bundle

REQUESTED_AT = datetime(2026, 1, 15, tzinfo=timezone.utc)
EXPIRES_AT = REQUESTED_AT + timedelta(hours=24)
PAYLOAD = {
    "thesis_id": "th-001",
    "as_of": "2026-01-15T00:00:00Z",
    "horizon_days": 30,
    "direction": "long",
    "rationale": "LNG contract backlog",
    "confidence": 0.62,
}
SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")


def _request(**overrides: object) -> BundleRequest:
    values: dict[str, object] = {
        "kind": "thesis",
        "subject_id": "ACME",
        "as_of": REQUESTED_AT,
        "payload": dict(PAYLOAD),
        "requested_by": "operator",
        "requested_at": REQUESTED_AT,
    }
    values.update(overrides)
    return BundleRequest.new(**values)  # type: ignore[arg-type]


def _identity() -> Identity:
    return Identity.from_seed(SEED)


def approve(*args: Any, **kwargs: Any) -> BundleRequest:
    kwargs.setdefault("identity", _identity())
    return _flow_approve(*args, **kwargs)


def _trusted(identity: Identity) -> dict[str, bytes]:
    return {identity.fingerprint(): identity.public_key_bytes()}


def _audit(tmp_path: Path) -> AuditLog:
    return AuditLog(tmp_path / "audit.jsonl")


def _events(tmp_path: Path) -> list[dict[str, object]]:
    path = tmp_path / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_audit_lines_are_compact_sorted_json_and_fsync_to_one_file(
    tmp_path: Path,
) -> None:
    log = _audit(tmp_path)
    log.append("requested", request_id="r1", actor="operator")
    log.append("approved", request_id="r1", actor="reviewer", at=REQUESTED_AT)

    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert raw.endswith("\n")
    first = raw.splitlines()[0]
    assert first == json.dumps(json.loads(first), sort_keys=True, separators=(",", ":"))
    assert [event["event"] for event in log.events()] == ["requested", "approved"]
    assert len(log.events()) == 2


def test_request_share_writes_pending_and_logs_requested(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    request = _request()

    path = request_share(request, tmp_path, log, at=REQUESTED_AT)

    assert path == tmp_path / ".pending" / f"{request.id}.json"
    assert BundleRequest.model_validate_json(path.read_text(encoding="utf-8")).id == request.id
    assert [event["event"] for event in _events(tmp_path)] == ["requested"]
    assert not list(tmp_path.glob("*.bundle.json"))


def test_sign_approved_refuses_a_request_that_was_never_approved(
    tmp_path: Path,
) -> None:
    log = _audit(tmp_path)
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)

    with pytest.raises(ValueError, match="approved"):
        sign_approved(request.id, _identity(), tmp_path, log, at=REQUESTED_AT)
    assert not list(tmp_path.glob("*.bundle.json"))


def test_approve_moves_the_request_and_a_second_decision_raises(
    tmp_path: Path,
) -> None:
    log = _audit(tmp_path)
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)

    approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)

    assert not (tmp_path / ".pending" / f"{request.id}.json").exists()
    assert (tmp_path / ".approved" / f"{request.id}.json").exists()
    with pytest.raises(ValueError):
        approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)
    with pytest.raises(ValueError):
        reject(request.id, "reviewer", "late", tmp_path, log, at=REQUESTED_AT)


def test_reject_deletes_the_request_and_writes_no_bundle(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)

    reject(request.id, "reviewer", "licensed data", tmp_path, log, at=REQUESTED_AT)

    assert not (tmp_path / ".pending" / f"{request.id}.json").exists()
    assert not list(tmp_path.glob("*.bundle.json"))
    events = _events(tmp_path)
    assert [event["event"] for event in events] == ["requested", "rejected"]
    assert events[-1]["detail"] == "licensed data"
    assert "signed" not in [event["event"] for event in events]

    # A bundle for that request, written by hand, still leaves <out> free of
    # bundles: nothing in the gate ever signs a rejected request.
    verdict = accept(
        sign_bundle(request, _identity()), _trusted(_identity()), log, now=REQUESTED_AT
    )
    assert verdict.status == "valid"
    assert not list(tmp_path.glob("*.bundle.json"))


def test_happy_path_request_approve_sign_verify_and_audit_order(
    tmp_path: Path,
) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)
    approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)

    signed = sign_approved(
        request.id, identity, tmp_path, log, at=REQUESTED_AT + timedelta(minutes=5)
    )
    bundle_path = tmp_path / f"{request.id}.bundle.json"
    verdict = verify_bundle(
        signed,
        _trusted(identity),
        now=REQUESTED_AT + timedelta(minutes=5),
    )

    assert bundle_path.exists()
    assert json.loads(bundle_path.read_text(encoding="utf-8"))["signature"]
    assert verdict.status == "valid"
    events = [event["event"] for event in _events(tmp_path)]
    assert events == ["requested", "approved", "signed"]
    times = [event["at"] for event in _events(tmp_path)]
    assert times == sorted(times)


def test_sign_approved_refuses_an_expired_approval(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)
    approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)

    with pytest.raises(ValueError, match="expired"):
        sign_approved(request.id, _identity(), tmp_path, log, at=EXPIRES_AT)
    assert not list(tmp_path.glob("*.bundle.json"))


def test_accept_logs_once_and_a_second_accept_is_replayed(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)
    bundle = sign_bundle(request, identity)
    moment = REQUESTED_AT + timedelta(minutes=1)

    first = accept(bundle, _trusted(identity), log, now=moment)
    second = accept(bundle, _trusted(identity), log, now=moment)

    assert first.status == "valid"
    assert second.status == "replayed"
    accepted = [event for event in _events(tmp_path) if event["event"] == "accepted"]
    assert len(accepted) == 1
    assert accepted[0]["detail"] == bundle.payload["nonce"]


def test_accept_refuses_an_expired_bundle_without_logging_it(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    request = _request()
    bundle = sign_bundle(request, identity)

    verdict = accept(
        bundle, _trusted(identity), log, now=EXPIRES_AT + timedelta(seconds=1)
    )

    assert verdict.status == "expired"
    assert not [event for event in _events(tmp_path) if event["event"] == "accepted"]


def test_expiry_instant_is_refused_by_both_the_signer_and_the_receiver(
    tmp_path: Path,
) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)
    approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)
    bundle = sign_bundle(request, identity)

    with pytest.raises(ValueError, match="expired"):
        sign_approved(request.id, identity, tmp_path, log, at=EXPIRES_AT)
    verdict = accept(bundle, _trusted(identity), log, now=EXPIRES_AT)

    assert verdict.status == "expired"
    assert not list(tmp_path.glob("*.bundle.json"))


def test_accept_does_not_log_an_unknown_signer(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    bundle = sign_bundle(_request(), identity)

    verdict = accept(bundle, {}, log, now=REQUESTED_AT)

    assert verdict.status == "unknown_signer"
    assert _events(tmp_path) == []


def test_bundle_round_trips_and_needs_no_store(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)
    approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)
    sign_approved(request.id, identity, tmp_path, log, at=REQUESTED_AT)
    bundle_path = tmp_path / f"{request.id}.bundle.json"

    document = json.loads(bundle_path.read_text(encoding="utf-8"))
    verdict = accept(document, _trusted(identity), log, now=REQUESTED_AT)

    assert isinstance(document, dict) and "payload" in document
    assert verdict.status == "valid"
    assert not hasattr(os.environ, "JANUS_DB")


# --- CLI: exit codes 0 valid, 2 refused gate, 3 unknown signer, 4 replay -----

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from typer.testing import CliRunner

from janus.cli import app

runner = CliRunner()


def _cli_identity(tmp_path: Path) -> Path:
    key = Ed25519PrivateKey.from_private_bytes(SEED)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = tmp_path / "identity.pem"
    path.write_bytes(pem)
    os.chmod(path, 0o600)
    return path


def _cli_args(tmp_path: Path, request_id: str) -> list[str]:
    return [
        "share", "gate",
        "--out", str(tmp_path),
        "--audit-log", str(tmp_path / "audit.jsonl"),
    ] + (["sign", request_id] if request_id else [])


def _stage(tmp_path: Path, payload: Path) -> str:
    result = runner.invoke(
        app,
        [
            "share", "gate", "request",
            "--kind", "thesis",
            "--subject", "ACME",
            "--payload", f"@{payload}",
            "--as-of", REQUESTED_AT.isoformat(),
            "--requested-by", "operator",
            "--requested-at", REQUESTED_AT.isoformat(),
            "--out", str(tmp_path),
            "--audit-log", str(tmp_path / "audit.jsonl"),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["id"]


@pytest.mark.parametrize("case", ["loose-directory", "symlink", "bad-pem"])
def test_cli_sign_identity_load_failures_exit_2(tmp_path: Path, case: str) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    request_id = _stage(tmp_path, payload_file)
    good = _cli_identity(tmp_path)
    identity = tmp_path / "identity-under-test.pem"
    if case == "loose-directory":
        loose = tmp_path / "loose"
        loose.mkdir()
        loose.chmod(0o755)
        identity = loose / "ed25519.pem"
    elif case == "symlink":
        os.symlink(good.name, identity)
    else:
        identity.write_text("not a PEM key", encoding="utf-8")
        os.chmod(identity, 0o600)

    result = runner.invoke(
        app,
        [
            "share", "gate", "sign", request_id,
            "--out", str(tmp_path),
            "--audit-log", str(tmp_path / "audit.jsonl"),
            "--identity", str(identity),
            "--at", REQUESTED_AT.isoformat(),
        ],
    )

    assert result.exit_code == 2
    assert "error [identity]" in result.output
    assert "Traceback" not in result.output
    assert not list(tmp_path.glob("*.bundle.json"))


def test_cli_sign_refuses_unapproved_request_with_exit_2(tmp_path: Path) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    request_id = _stage(tmp_path, payload_file)
    identity = _cli_identity(tmp_path)

    result = runner.invoke(
        app,
        [
            "share", "gate", "sign", request_id,
            "--out", str(tmp_path),
            "--audit-log", str(tmp_path / "audit.jsonl"),
            "--identity", str(identity),
        ],
    )

    assert result.exit_code == 2
    assert "not approved" in result.output
    assert not list(tmp_path.glob("*.bundle.json"))


def test_cli_accept_replay_and_unknown_signer_exit_codes(tmp_path: Path) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    identity = _cli_identity(tmp_path)
    request_id = _stage(tmp_path, payload_file)
    base = ["share", "gate", "--out", str(tmp_path), "--audit-log", str(tmp_path / "audit.jsonl")]
    assert runner.invoke(
        app, base[:2] + ["approve", request_id, "--by", "reviewer", "--identity", str(identity),
                         "--out", str(tmp_path), "--audit-log", str(tmp_path / "audit.jsonl")]
    ).exit_code == 0
    assert runner.invoke(
        app, base[:2] + ["sign", request_id, "--out", str(tmp_path),
                         "--audit-log", str(tmp_path / "audit.jsonl"), "--identity", str(identity),
                         "--at", REQUESTED_AT.isoformat()]
    ).exit_code == 0

    trusted = tmp_path / "trusted.json"
    key = Identity.from_seed(SEED)
    trusted.write_text(json.dumps({key.fingerprint(): key.public_key_b64()}), encoding="utf-8")
    bundle = next(tmp_path.glob("*.bundle.json"))
    accept = [
        "share", "gate", "accept", str(bundle),
        "--trusted", str(trusted),
        "--audit-log", str(tmp_path / "audit.jsonl"),
        "--now", REQUESTED_AT.isoformat(),
    ]

    first = runner.invoke(app, accept)
    second = runner.invoke(app, accept)
    unknown = tmp_path / "unknown.json"
    unknown.write_text(json.dumps({"deadbeef": key.public_key_b64()}), encoding="utf-8")

    assert first.exit_code == 0, first.output
    assert second.exit_code == 4 and "replayed" in second.output
    third = runner.invoke(
        app,
        [
            "share", "gate", "accept", str(bundle),
            "--trusted", str(unknown),
            "--audit-log", str(tmp_path / "audit.jsonl"),
            "--now", REQUESTED_AT.isoformat(),
        ],
    )
    assert third.exit_code == 3 and "unknown_signer" in third.output

    late = runner.invoke(
        app,
        [
            "share", "gate", "accept", str(bundle),
            "--trusted", str(trusted),
            "--audit-log", str(tmp_path / "audit.jsonl"),
            "--now", EXPIRES_AT + timedelta(seconds=1),
        ],
    )
    assert late.exit_code == 4 and "expired" in late.output


def _signed_bundle(tmp_path: Path) -> tuple[str, Path, Path]:
    """Stage, approve and sign one request through the CLI."""

    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    identity = _cli_identity(tmp_path)
    request_id = _stage(tmp_path, payload_file)
    common = ["--out", str(tmp_path), "--audit-log", str(tmp_path / "audit.jsonl")]
    approved = runner.invoke(
        app, ["share", "gate", "approve", request_id, "--by", "reviewer", "--identity", str(identity), *common]
    )
    assert approved.exit_code == 0, approved.output
    signed = runner.invoke(
        app,
        [
            "share", "gate", "sign", request_id, *common,
            "--identity", str(identity), "--at", REQUESTED_AT.isoformat(),
        ],
    )
    assert signed.exit_code == 0, signed.output
    trusted = tmp_path / "trusted.json"
    key = Identity.from_seed(SEED)
    trusted.write_text(
        json.dumps({key.fingerprint(): key.public_key_b64()}), encoding="utf-8"
    )
    return request_id, tmp_path / f"{request_id}.bundle.json", trusted


def test_cli_a_second_approve_or_a_reject_after_approval_exit_2(tmp_path: Path) -> None:
    request_id, bundle, _trusted_path = _signed_bundle(tmp_path)
    common = ["--out", str(tmp_path), "--audit-log", str(tmp_path / "audit.jsonl")]

    second = runner.invoke(
        app, ["share", "gate", "approve", request_id, "--by", "reviewer", "--identity", str(tmp_path / "identity.pem"), *common]
    )
    rejected = runner.invoke(
        app,
        [
            "share", "gate", "reject", request_id, "--by", "reviewer",
            "--reason", "too late", *common,
        ],
    )

    assert second.exit_code == 2 and "already approved" in second.output
    assert rejected.exit_code == 2 and "already approved" in rejected.output
    assert bundle.exists()


def test_cli_reject_pending_request_exits_0_and_leaves_no_bundle(tmp_path: Path) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    request_id = _stage(tmp_path, payload_file)
    common = ["--out", str(tmp_path), "--audit-log", str(tmp_path / "audit.jsonl")]

    result = runner.invoke(
        app,
        [
            "share", "gate", "reject", request_id, "--by", "reviewer",
            "--reason", "not licensed", *common,
        ],
    )

    assert result.exit_code == 0
    assert f"rejected {request_id}" in result.output
    assert not (tmp_path / f"{request_id}.bundle.json").exists()
    assert [event["event"] for event in _events(tmp_path)] == ["requested", "rejected"]


def test_cli_request_refuses_an_unknown_kind_with_exit_2(tmp_path: Path) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(PAYLOAD), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "share", "gate", "request", "--kind", "rumour", "--subject", "ACME",
            "--payload", f"@{payload_file}",
            "--as-of", REQUESTED_AT.isoformat(),
            "--out", str(tmp_path), "--audit-log", str(tmp_path / "audit.jsonl"),
        ],
    )

    assert result.exit_code == 2
    assert "kind must be one of" in result.output
    assert not (tmp_path / ".pending").exists()


def test_cli_request_refuses_bad_payload_json_with_exit_2(tmp_path: Path) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text("{not json", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "share", "gate", "request", "--kind", "thesis", "--subject", "ACME",
            "--payload", f"@{payload_file}",
            "--as-of", REQUESTED_AT.isoformat(),
            "--out", str(tmp_path), "--audit-log", str(tmp_path / "audit.jsonl"),
        ],
    )

    assert result.exit_code == 2
    assert "not valid JSON" in result.output
    assert not (tmp_path / ".pending").exists()


def test_cli_accept_refuses_an_unreadable_bundle_with_exit_2(tmp_path: Path) -> None:
    trusted = tmp_path / "trusted.json"
    trusted.write_text("{}", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "share", "gate", "accept", str(tmp_path / "missing.bundle.json"),
            "--trusted", str(trusted),
            "--audit-log", str(tmp_path / "audit.jsonl"),
        ],
    )

    assert result.exit_code == 2
    assert "malformed" in result.output


def test_cli_accept_refuses_malformed_json_with_exit_2(tmp_path: Path) -> None:
    trusted = tmp_path / "trusted.json"
    trusted.write_text("{}", encoding="utf-8")
    broken = tmp_path / "broken.bundle.json"
    broken.write_text("{not json", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "share", "gate", "accept", str(broken),
            "--trusted", str(trusted),
            "--audit-log", str(tmp_path / "audit.jsonl"),
        ],
    )

    assert result.exit_code == 2
    assert "malformed" in result.output


def test_cli_accept_refuses_a_one_byte_payload_change_with_exit_4(tmp_path: Path) -> None:
    _request_id, bundle, trusted = _signed_bundle(tmp_path)
    document = json.loads(bundle.read_text(encoding="utf-8"))
    document["payload"]["payload"]["horizon_days"] = 31
    bundle.write_text(json.dumps(document), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "share", "gate", "accept", str(bundle),
            "--trusted", str(trusted),
            "--audit-log", str(tmp_path / "audit.jsonl"),
            "--now", REQUESTED_AT.isoformat(),
        ],
    )

    assert result.exit_code == 4
    assert "invalid_signature" in result.output


def test_cli_accept_refuses_a_wrong_snapshot_digest_with_exit_4(tmp_path: Path) -> None:
    identity = _identity()
    document = sign_bundle(_request(), identity).to_dict()
    document["payload"]["snapshot_sha256"] = "0" * 64
    document["signature"] = base64.b64encode(
        identity.sign(canonical_bytes(document["payload"]))
    ).decode("ascii")
    path = tmp_path / "forged.bundle.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    trusted = tmp_path / "trusted.json"
    trusted.write_text(
        json.dumps({identity.fingerprint(): identity.public_key_b64()}),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "share", "gate", "accept", str(path),
            "--trusted", str(trusted),
            "--audit-log", str(tmp_path / "audit.jsonl"),
            "--now", REQUESTED_AT.isoformat(),
        ],
    )

    assert result.exit_code == 4
    assert "snapshot_mismatch" in result.output


def test_audit_refuses_a_naive_timestamp_and_writes_nothing(tmp_path: Path) -> None:
    log = _audit(tmp_path)

    with pytest.raises(ValueError, match="timezone"):
        log.append(
            "requested",
            request_id="r1",
            actor="operator",
            at=datetime(2026, 1, 15),  # noqa: DTZ001 - the point of the test
        )

    assert log.events() == []


ABSENT_ID = "0" * 32


def test_unknown_request_ids_are_typed_refusals(tmp_path: Path) -> None:
    log = _audit(tmp_path)

    with pytest.raises(KeyError):
        approve(ABSENT_ID, "reviewer", tmp_path, log)
    with pytest.raises(KeyError):
        reject(ABSENT_ID, "reviewer", "why", tmp_path, log)
    with pytest.raises(ValueError, match="not approved"):
        sign_approved(ABSENT_ID, _identity(), tmp_path, log)


def test_a_request_id_that_is_a_path_is_refused_before_any_file_is_touched(
    tmp_path: Path,
) -> None:
    log = _audit(tmp_path)
    # A parseable request, not merely a file that fails validation: without the
    # id check, ``reject("../notes")`` would load this and delete it.
    victim = tmp_path / "notes.json"
    victim.write_text(
        json.dumps(_request().bundle_payload(), indent=2), encoding="utf-8"
    )
    (tmp_path / ".pending").mkdir()

    for request_id in (
        "../notes",
        str(tmp_path / "notes"),
        "..",
        "0" * 31 + "/",
    ):
        with pytest.raises(ValueError, match="32-character lowercase hex"):
            approve(request_id, "reviewer", tmp_path, log)
        with pytest.raises(ValueError, match="32-character lowercase hex"):
            reject(request_id, "reviewer", "why", tmp_path, log)
        with pytest.raises(ValueError, match="32-character lowercase hex"):
            sign_approved(request_id, _identity(), tmp_path, log)

    assert victim.exists()
    assert log.events() == []
    assert not list(tmp_path.glob("*.bundle.json"))


def _race_four_accepts(
    trusted: dict[str, bytes], bundle: object, moment: datetime
) -> tuple[list[str], int]:
    """Four threads accept one bundle at once; return their verdicts and lines."""

    import tempfile
    import threading

    log = AuditLog(Path(tempfile.mkdtemp()) / "audit.jsonl")
    barrier = threading.Barrier(4)
    verdicts: list[str] = []
    collected = threading.Lock()

    def worker() -> None:
        barrier.wait()
        verdict = accept(bundle, trusted, log, now=moment)  # type: ignore[arg-type]
        with collected:
            verdicts.append(verdict.status)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return verdicts, len([e for e in log.events() if e["event"] == "accepted"])


def test_concurrent_accepts_of_one_bundle_write_exactly_one_accepted_line() -> None:
    """Fifty rounds of four racing accepts: one ``valid`` and one line per round.

    A fresh log per round keeps the rounds independent; without
    ``AuditLog.exclusive`` most rounds record two, three or four ``accepted``
    lines for the same nonce (measured: 3 lines in the first mutated round).
    """

    identity = _identity()
    trusted = _trusted(identity)
    bundle = sign_bundle(_request(), identity)
    moment = REQUESTED_AT + timedelta(minutes=1)

    for _round in range(50):
        verdicts, accepted = _race_four_accepts(trusted, bundle, moment)
        assert accepted == 1
        assert verdicts.count("valid") == 1
        assert verdicts.count("replayed") == 3


def test_gate_artifacts_are_private(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)
    approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)
    sign_approved(request.id, identity, tmp_path, log, at=REQUESTED_AT)

    for path in (
        tmp_path / f"{request.id}.bundle.json",
        tmp_path / flow_module.APPROVED_DIR / f"{request.id}.json",
        log.path,
    ):
        assert path.stat().st_mode & 0o777 == 0o600, path
    assert (tmp_path / flow_module.PENDING_DIR).stat().st_mode & 0o777 == 0o700


def test_signing_replaces_a_planted_bundle_symlink_instead_of_writing_through_it(
    tmp_path: Path,
) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)
    approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)

    victim = tmp_path / "victim.json"
    victim.write_text("original", encoding="utf-8")
    planted = tmp_path / f"{request.id}.bundle.json"
    planted.symlink_to(victim)

    sign_approved(request.id, identity, tmp_path, log, at=REQUESTED_AT)

    assert victim.read_text(encoding="utf-8") == "original"
    assert not planted.is_symlink()
    assert planted.read_text(encoding="utf-8").startswith("{")


def test_audit_refuses_a_symlinked_log(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "audit.jsonl"
    link.symlink_to(target)

    with pytest.raises(OSError):
        AuditLog(link).append(
            "requested", request_id=ABSENT_ID, actor="operator", at=REQUESTED_AT
        )

    assert target.read_text(encoding="utf-8") == ""


def test_a_torn_final_line_does_not_block_a_later_accept(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    bundle = sign_bundle(_request(), identity)
    moment = REQUESTED_AT + timedelta(minutes=1)

    first = accept(bundle, _trusted(identity), log, now=moment)
    with log.path.open("a", encoding="utf-8") as handle:
        handle.write('{"at": "2026-01-15T00:00')
    second = accept(bundle, _trusted(identity), log, now=moment)

    assert first.status == "valid"
    assert second.status == "replayed"


def test_accept_refuses_a_wrong_snapshot_digest_even_when_the_signature_is_ours(
    tmp_path: Path,
) -> None:
    log = _audit(tmp_path)
    identity = _identity()
    document = sign_bundle(_request(), identity).to_dict()
    document["payload"]["snapshot_sha256"] = "0" * 64
    document["signature"] = base64.b64encode(
        identity.sign(canonical_bytes(document["payload"]))
    ).decode("ascii")

    verdict = accept(document, _trusted(identity), log, now=REQUESTED_AT)

    assert verdict.status == "snapshot_mismatch"
    assert log.events() == []


def test_accept_of_an_unreadable_bundle_is_malformed(tmp_path: Path) -> None:
    verdict = accept(tmp_path / "missing.bundle.json", {}, _audit(tmp_path))

    assert verdict.status == "malformed"


# --- rework hand: torn tail (B1) and OS failures on the gate itself (B2) -----


@pytest.mark.parametrize(
    "tear",
    [
        '{"at": "2026-01-15T00:00',  # crash mid-write, no trailing newline
        '{"at": "2026-01-15T00:00"\n',  # a newline-terminated line that is not JSON
    ],
)
def test_a_torn_tail_is_repaired_so_the_next_accept_still_replay_checks(
    tmp_path: Path, tear: str
) -> None:
    """A crash must not switch replay detection off for every later accept.

    The repair drops only the bad tail, so the *next* accept is recorded and a
    second one is refused. Accepting the same bundle again would only re-read a
    log that was never appended to after the tear, and would pass even with the
    hole in place.
    """

    log = _audit(tmp_path)
    identity = _identity()
    trusted = _trusted(identity)
    moment = REQUESTED_AT + timedelta(minutes=1)
    first_bundle = sign_bundle(_request(), identity)
    assert accept(first_bundle, trusted, log, now=moment).status == "valid"

    with log.path.open("a", encoding="utf-8") as handle:
        handle.write(tear)

    second_bundle = sign_bundle(_request(), identity)
    second = accept(second_bundle, trusted, log, now=moment)
    third = accept(second_bundle, trusted, log, now=moment)

    assert second.status == "valid"
    assert third.status == "replayed"
    accepted = {
        event["detail"] for event in log.events() if event["event"] == "accepted"
    }
    assert accepted == {
        first_bundle.payload["nonce"],
        second_bundle.payload["nonce"],
    }
    assert log.accepted_nonces() == accepted


def test_cli_request_types_an_unwritable_out_as_exit_2(tmp_path: Path) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    locked = tmp_path / "locked-out"
    locked.mkdir()
    os.chmod(locked, 0o555)
    try:
        result = runner.invoke(
            app,
            [
                "share", "gate", "request", "--kind", "thesis", "--subject", "ACME",
                "--payload", f"@{payload_file}",
                "--as-of", REQUESTED_AT.isoformat(),
                "--out", str(locked), "--audit-log", str(tmp_path / "audit.jsonl"),
            ],
        )
    finally:
        os.chmod(locked, 0o755)

    assert result.exit_code == 2, result.output
    assert "refused" in result.output
    assert "Traceback" not in result.output


def test_cli_request_types_an_unwritable_audit_directory_as_exit_2(
    tmp_path: Path,
) -> None:
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    locked = tmp_path / "locked-audit"
    locked.mkdir()
    os.chmod(locked, 0o555)
    try:
        result = runner.invoke(
            app,
            [
                "share", "gate", "request", "--kind", "thesis", "--subject", "ACME",
                "--payload", f"@{payload_file}",
                "--as-of", REQUESTED_AT.isoformat(),
                "--out", str(tmp_path),
                "--audit-log", str(locked / "audit.jsonl"),
            ],
        )
    finally:
        os.chmod(locked, 0o755)

    assert result.exit_code == 2, result.output
    assert "refused" in result.output
    assert "Traceback" not in result.output


def test_cli_accept_types_an_unwritable_audit_log_as_exit_2(tmp_path: Path) -> None:
    _request_id, bundle, trusted = _signed_bundle(tmp_path)
    locked = tmp_path / "locked-accept-audit"
    locked.mkdir()
    os.chmod(locked, 0o555)
    try:
        result = runner.invoke(
            app,
            [
                "share", "gate", "accept", str(bundle),
                "--trusted", str(trusted),
                "--audit-log", str(locked / "audit.jsonl"),
                "--now", REQUESTED_AT.isoformat(),
            ],
        )
    finally:
        os.chmod(locked, 0o755)

    assert result.exit_code == 2, result.output
    assert "refused" in result.output
    assert "Traceback" not in result.output


def test_a_record_that_lost_only_its_newline_keeps_its_nonce(tmp_path: Path) -> None:
    """The one-byte tear: the log must not grow a NUL and swallow a record.

    Security's repro on ``2bd9f2c0``: truncating just the final newline made
    ``_repair_tail`` compute an offset one past the end, ``ftruncate`` extended
    the file, the next ``accepted`` line merged into a single unparseable line,
    ``accepted_nonces()`` returned an empty set and the same bundle was accepted
    again — and the following append truncated the whole log to zero.
    """

    log = _audit(tmp_path)
    identity = _identity()
    trusted = _trusted(identity)
    moment = REQUESTED_AT + timedelta(minutes=1)
    first = sign_bundle(_request(), identity)
    assert accept(first, trusted, log, now=moment).status == "valid"

    written = log.path.read_bytes()
    assert written.endswith(b"\n")
    log.path.write_bytes(written[:-1])

    second = sign_bundle(_request(), identity)
    assert accept(second, trusted, log, now=moment).status == "valid"

    raw = log.path.read_bytes()
    assert b"\x00" not in raw
    assert log.accepted_nonces() == {
        first.payload["nonce"],
        second.payload["nonce"],
    }
    assert accept(second, trusted, log, now=moment).status == "replayed"

    third = sign_bundle(_request(), identity)
    assert accept(third, trusted, log, now=moment).status == "valid"
    assert log.accepted_nonces() == {
        first.payload["nonce"],
        second.payload["nonce"],
        third.payload["nonce"],
    }


def test_an_unparseable_non_empty_log_is_refused_not_truncated(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    original = b'{"event": "accepted"'
    log.path.write_bytes(original)

    with pytest.raises(ValueError, match="no parseable record"):
        log.append(
            "requested",
            request_id="0" * 32,
            actor="operator",
            at=REQUESTED_AT,
        )

    assert log.path.read_bytes() == original


# ---------------------------------------------------------------------------
# #398: every append path shares one flock, and a fork cannot inherit a claim
# to it. The design is the card's option 1: ``exclusive()`` is a plain
# non-reentrant flock, ``append()`` always takes it, and ``accept()`` uses the
# explicit ``append_locked()`` while its outer section is held.
# ---------------------------------------------------------------------------


def test_flock_shape_for_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One ``[LOCK_EX, LOCK_UN]`` pair per outermost section, no fd leak."""

    operations: list[int] = []
    real_flock = fcntl.flock

    def spy(descriptor: int, operation: int) -> None:
        operations.append(operation)
        real_flock(descriptor, operation)

    monkeypatch.setattr(fcntl, "flock", spy)
    log = _audit(tmp_path)
    log.append("requested", request_id="r1", actor="operator", at=REQUESTED_AT)
    assert operations == [fcntl.LOCK_EX, fcntl.LOCK_UN]

    operations.clear()
    with log.exclusive():
        log.append_locked("approved", request_id="r1", actor="reviewer", at=REQUESTED_AT)
    assert operations == [fcntl.LOCK_EX, fcntl.LOCK_UN]

    before = len(os.listdir("/proc/self/fd"))
    for _ in range(100):
        log.append("requested", request_id="r2", actor="operator", at=REQUESTED_AT)
    after = len(os.listdir("/proc/self/fd"))
    assert after == before
    assert [event["event"] for event in log.events()][-1] == "requested"


@pytest.mark.parametrize("path", ["request", "approve", "reject", "sign"])
def test_every_flow_append_path_waits_for_the_lock(
    tmp_path: Path, path: str
) -> None:
    """A worker parked in any transition's append cannot finish under the lock.

    Red on ``d13b566f``: every path completes in ~0.04 s because only
    ``accept()`` took ``exclusive()``.
    """

    log = _audit(tmp_path)
    identity = _identity()
    finished = threading.Event()

    def worker() -> None:
        request = _request()
        request_share(request, tmp_path, log, at=REQUESTED_AT)
        if path == "approve":
            approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)
        elif path == "reject":
            reject(request.id, "reviewer", "not approved", tmp_path, log, at=REQUESTED_AT)
        elif path == "sign":
            approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)
            sign_approved(request.id, identity, tmp_path, log, at=REQUESTED_AT)
        finished.set()

    thread = threading.Thread(target=worker)
    with log.exclusive():
        thread.start()
        assert not finished.wait(0.2), f"{path} appended without the lock"
    thread.join(timeout=10)
    assert finished.is_set()
    assert [event["event"] for event in log.events()][-1] in {
        "requested",
        "approved",
        "rejected",
        "signed",
    }


def _fork_child(child) -> tuple[int, int]:
    """Fork ``child``, return ``(pid, read_fd)``; the caller holds any lock."""

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - child process
        try:
            os.close(read_fd)
            start = time.monotonic()
            try:
                result = child()
                payload = f"{time.monotonic() - start} {result}"
            except BaseException as exc:  # report, then leave the child
                payload = f"error {type(exc).__name__}: {exc}"
            os.write(write_fd, payload.encode("utf-8"))
            os.close(write_fd)
        finally:
            os._exit(0)
    os.close(write_fd)
    return pid, read_fd


def _collect(pid: int, read_fd: int, timeout: float = 10.0) -> tuple[float, str]:
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chunk = os.read(read_fd, 4096)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(read_fd)
    os.waitpid(pid, 0)
    payload = b"".join(chunks).decode("utf-8").strip()
    elapsed_text, _, status = payload.partition(" ")
    return float(elapsed_text), status


def test_forked_child_accept_blocks_until_parent_releases(tmp_path: Path) -> None:
    """The ``f200253`` regression: a forked child must take its own flock."""

    log = _audit(tmp_path)
    identity = _identity()
    trusted = _trusted(identity)
    bundle = sign_bundle(_request(), identity)
    moment = REQUESTED_AT + timedelta(minutes=1)

    with log.exclusive():
        pid, read_fd = _fork_child(
            lambda: accept(bundle, trusted, log, now=moment).status
        )
        time.sleep(0.35)

    elapsed, status = _collect(pid, read_fd)
    assert status == "valid"
    assert elapsed >= 0.25, f"child accepted in {elapsed:.3f}s inside the parent's section"


def test_forked_child_public_append_takes_the_lock(tmp_path: Path) -> None:
    """Residual (3): a bare ``append()`` in a child blocks on the parent's flock."""

    log = _audit(tmp_path)

    with log.exclusive():
        pid, read_fd = _fork_child(
            lambda: log.append(
                "requested", request_id="c" * 32, actor="child", at=REQUESTED_AT
            )["event"]
        )
        time.sleep(0.35)

    elapsed, status = _collect(pid, read_fd)
    assert status == "requested"
    assert elapsed >= 0.25, f"child appended in {elapsed:.3f}s without the lock"
    assert log.path.read_bytes().count(b"\n") == 1


def test_two_processes_append_while_a_repair_runs(tmp_path: Path) -> None:
    """Two child processes append onto a tail that lost its newline.

    Each round keeps the seeded record and gains exactly one line per child:
    no line is merged, no NUL, no blank line, and neither child's record is
    lost to the other's tail repair.
    """

    for round_number in range(20):
        log = AuditLog(tmp_path / f"audit-{round_number}.jsonl")
        seeded = {
            "at": REQUESTED_AT.isoformat(),
            "event": "requested",
            "request_id": "f" * 32,
            "actor": "seed",
            "detail": None,
        }
        log.path.write_bytes(
            json.dumps(seeded, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        pids: list[int] = []
        for index in range(2):
            pid = os.fork()
            if pid == 0:  # pragma: no cover - child process
                try:
                    AuditLog(log.path).append(
                        "requested",
                        request_id=f"{index:032x}",
                        actor=f"child-{index}",
                        at=REQUESTED_AT,
                    )
                except BaseException:
                    os._exit(1)
                else:
                    os._exit(0)
            pids.append(pid)
        for pid in pids:
            _, status = os.waitpid(pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0

        raw = log.path.read_bytes()
        assert b"\x00" not in raw
        assert b"\n\n" not in raw
        lines = [line for line in raw.splitlines() if line.strip()]
        assert len(lines) == 3, raw  # the seeded record + one line per child
        records = [json.loads(line) for line in lines]
        assert records[0] == seeded
        # Either child may win the lock first; both must be present exactly
        # once. Ordering is the lock's business, not the filesystem's.
        assert {record["request_id"] for record in records[1:]} == {
            "0" * 32,
            "0" * 31 + "1",
        }
        assert all(record["event"] == "requested" for record in records)


def test_locked_append_inside_exclusive_does_not_deadlock(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    with log.exclusive():
        log.append_locked("requested", request_id="r1", actor="operator", at=REQUESTED_AT)
    assert [event["event"] for event in log.events()] == ["requested"]


# ---------------------------------------------------------------------------
# #406: a damaged log must fail closed: a NUL splice is refused before any
# truncate, a JSON-parseable non-record is refused by both readers, and a log
# whose only record was torn names the human reset instead of guessing.
# ---------------------------------------------------------------------------


def _record_line(
    event: str, request_id: str, *, actor: str = "operator", detail: object = None
) -> bytes:
    return json.dumps(
        {
            "at": REQUESTED_AT.isoformat(),
            "event": event,
            "request_id": request_id,
            "actor": actor,
            "detail": detail,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _spliced_log(tmp_path: Path, nonce: str) -> tuple[AuditLog, bytes]:
    log = _audit(tmp_path)
    prefix = _record_line("accepted", "r0", detail="a" * 32)
    joined = _record_line("accepted", "r1", detail=nonce)
    data = prefix + b"\n" + joined + b"\x00" + joined + b"\n"
    log.path.write_bytes(data)
    return log, data


def test_nul_spliced_tail_does_not_replay(tmp_path: Path) -> None:
    """The motivating case: the spliced nonce must not let the bundle replay."""

    identity = _identity()
    trusted = _trusted(identity)
    bundle = sign_bundle(_request(), identity)
    moment = REQUESTED_AT + timedelta(minutes=1)
    nonce = bundle.payload["nonce"]
    log, data = _spliced_log(tmp_path, nonce)

    with pytest.raises(ValueError, match="NUL"):
        accept(bundle, trusted, log, now=moment)
    assert log.path.read_bytes() == data


def test_cli_accept_refuses_a_nul_spliced_log_with_exit_2(tmp_path: Path) -> None:
    request_id, bundle, trusted = _signed_bundle(tmp_path)
    audit_path = tmp_path / "audit.jsonl"
    nonce = json.loads(bundle.read_text(encoding="utf-8"))["payload"]["nonce"]
    joined = _record_line("accepted", request_id, detail=nonce)
    data = audit_path.read_bytes() + joined + b"\x00" + joined + b"\n"
    audit_path.write_bytes(data)

    result = runner.invoke(
        app,
        [
            "share", "gate", "accept", str(bundle),
            "--trusted", str(trusted),
            "--audit-log", str(audit_path),
            "--now", REQUESTED_AT.isoformat(),
        ],
    )

    assert result.exit_code == 2, result.output
    assert "refused:" in result.output
    assert "NUL" in result.output and "2bd9f2c0" in result.output
    assert str(audit_path) in result.output
    assert "Traceback" not in result.output
    assert audit_path.read_bytes() == data


def test_nul_splice_is_refused_at_append_not_truncated(tmp_path: Path) -> None:
    log, data = _spliced_log(tmp_path, "b" * 32)

    with pytest.raises(ValueError, match="NUL"):
        log.append("requested", request_id="r2", actor="operator", at=REQUESTED_AT)
    assert log.path.read_bytes() == data


def test_mid_log_nul_splice_is_named_by_events(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    joined = _record_line("accepted", "r1", detail="c" * 32)
    data = (
        _record_line("requested", "r0")
        + b"\n"
        + joined
        + b"\x00"
        + joined
        + b"\n"
        + _record_line("signed", "r2")
        + b"\n"
    )
    log.path.write_bytes(data)

    with pytest.raises(ValueError, match="NUL") as excinfo:
        log.events()
    assert "line 2" in str(excinfo.value)
    assert "2bd9f2c0" in str(excinfo.value)


def test_documented_nul_splice_recovery_restores_both_nonces(tmp_path: Path) -> None:
    """The documented split (same helper) recovers both records, then replays."""

    identity = _identity()
    trusted = _trusted(identity)
    bundle = sign_bundle(_request(), identity)
    moment = REQUESTED_AT + timedelta(minutes=1)
    nonce = bundle.payload["nonce"]
    other = "d" * 32
    pair = (
        _record_line("accepted", "r1", detail=other)
        + b"\x00"
        + _record_line("accepted", "r1", detail=nonce)
    )
    log = _audit(tmp_path)
    log.path.write_bytes(pair + b"\n")

    copy = tmp_path / "audit.copy.jsonl"
    copy.write_bytes(log.path.read_bytes())
    parts: list[bytes] = []
    for line in copy.read_bytes().split(b"\n"):
        split = split_nul_splice(line)
        if split is not None:
            parts.extend(split)
        elif line:
            parts.append(line)
    recovered = tmp_path / "audit.recovered.jsonl"
    descriptor = os.open(recovered, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(b"\n".join(parts) + b"\n")

    fixed = AuditLog(recovered)
    assert fixed.accepted_nonces() == {other, nonce}
    assert accept(bundle, trusted, fixed, now=moment).status == "replayed"
    assert recovered.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("tail", [b"1", b"123", b'"x"', b"[]", b"null"])
def test_non_record_tail_is_refused_not_appended(tmp_path: Path, tail: bytes) -> None:
    log = _audit(tmp_path)
    data = _record_line("requested", "r0") + b"\n" + tail + b"\n"
    log.path.write_bytes(data)

    with pytest.raises(ValueError, match="not an audit record"):
        log.append("requested", request_id="r1", actor="operator", at=REQUESTED_AT)
    assert log.path.read_bytes() == data


def _request_cli_args(tmp_path: Path, payload: Path, audit_path: Path) -> list[str]:
    return [
        "share", "gate", "request",
        "--kind", "thesis",
        "--subject", "ACME",
        "--payload", f"@{payload}",
        "--as-of", REQUESTED_AT.isoformat(),
        "--requested-by", "operator",
        "--requested-at", REQUESTED_AT.isoformat(),
        "--out", str(tmp_path),
        "--audit-log", str(audit_path),
        "--json",
    ]


def test_cli_request_refuses_a_non_record_tail_with_exit_2(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    data = _record_line("requested", "r0") + b"\n123\n"
    audit_path.write_bytes(data)
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(PAYLOAD), encoding="utf-8")

    result = runner.invoke(app, _request_cli_args(tmp_path, payload, audit_path))

    assert result.exit_code == 2, result.output
    assert "refused:" in result.output and "not an audit record" in result.output
    assert "Traceback" not in result.output
    assert audit_path.read_bytes() == data


def test_cli_accept_refuses_a_non_record_log_with_exit_2(tmp_path: Path) -> None:
    _request_id, bundle, trusted = _signed_bundle(tmp_path)
    audit_path = tmp_path / "audit.jsonl"
    audit_path.write_bytes(b"123\n")

    result = runner.invoke(
        app,
        [
            "share", "gate", "accept", str(bundle),
            "--trusted", str(trusted),
            "--audit-log", str(audit_path),
            "--now", REQUESTED_AT.isoformat(),
        ],
    )

    assert result.exit_code == 2, result.output
    assert "refused:" in result.output
    assert "not an audit record" in result.output
    assert "Traceback" not in result.output


def test_record_guard_accepts_every_shape_append_writes(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    log.append("requested", request_id="r", actor="operator", at=REQUESTED_AT)
    log.append("approved", request_id="r", actor="operator", at=REQUESTED_AT)
    log.append("rejected", request_id="r", actor="operator", detail=None, at=REQUESTED_AT)
    log.append(
        "signed", request_id="r", actor="operator",
        detail={"note": "naïve"}, at=REQUESTED_AT,
    )
    log.append("accepted", request_id="r", actor="operator", detail="n", at=REQUESTED_AT)

    events = log.events()
    assert [event["event"] for event in events] == [
        "requested", "approved", "rejected", "signed", "accepted",
    ]
    assert log.accepted_nonces() == {"n"}


def test_a_parsed_object_missing_a_required_field_is_refused(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    data = b'{"event": "accepted"}\n'
    log.path.write_bytes(data)

    with pytest.raises(ValueError, match="not an audit record"):
        log.events()
    with pytest.raises(ValueError, match="not an audit record"):
        log.append("requested", request_id="r", actor="operator", at=REQUESTED_AT)
    assert log.path.read_bytes() == data


def test_torn_only_log_message_names_the_reset(tmp_path: Path) -> None:
    log = _audit(tmp_path)
    data = b'{"event": "accepted"'
    log.path.write_bytes(data)

    with pytest.raises(ValueError) as excinfo:
        log.append("requested", request_id="r", actor="operator", at=REQUESTED_AT)
    message = str(excinfo.value)
    assert str(log.path) in message
    assert "remove" in message and "cannot be repaired" in message
    assert log.path.read_bytes() == data


def test_cli_request_torn_only_log_still_exits_2_with_the_hint(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    audit_path.write_bytes(b'{"event": "accepted"')
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(PAYLOAD), encoding="utf-8")

    result = runner.invoke(app, _request_cli_args(tmp_path, payload, audit_path))

    assert result.exit_code == 2, result.output
    assert "refused:" in result.output
    assert f"remove {audit_path}" in result.output
    assert "Traceback" not in result.output


def test_threat_model_documents_the_torn_first_record_reset() -> None:
    document = (Path(__file__).resolve().parents[1] / "docs" / "SECURITY-THREAT-MODEL.md").read_text(
        encoding="utf-8"
    )
    assert "cannot be repaired" in document
    assert "may be accepted again" in document


# --- #817: signed approval stamps --------------------------------------------


def _payload(tmp_path: Path) -> Path:
    path = tmp_path / "payload.json"
    path.write_text(json.dumps(PAYLOAD), encoding="utf-8")
    return path


def _gate_cli(tmp_path: Path, *args: str):
    return runner.invoke(app, ["share", "gate", *args, "--out", str(tmp_path), "--audit-log", str(tmp_path / "audit.jsonl")])


def _accept(tmp_path: Path, bundle: Path, stamp: Path, trusted: Path, now: datetime):
    args = ["share", "gate", "accept", str(bundle), "--approval", str(stamp), "--trusted", str(trusted),
            "--audit-log", str(tmp_path / "audit.jsonl"), "--now", now.isoformat()]
    return runner.invoke(app, args)


def test_ac1_approve_stamps_request_fields_and_signature_verifies(tmp_path: Path) -> None:
    request_id, _bundle, _trusted = _signed_bundle(tmp_path)
    approved = json.loads((tmp_path / ".approved" / f"{request_id}.json").read_text(encoding="utf-8"))
    stamp = json.loads((tmp_path / ".approved" / f"{request_id}.approval.json").read_text(encoding="utf-8"))
    assert (stamp["request_id"], stamp["nonce"], stamp["snapshot_sha256"]) == (approved["id"], approved["nonce"], approved["snapshot_sha256"])
    Ed25519PublicKey.from_public_bytes(base64.b64decode(stamp["signer"]["public_key"])).verify(
        base64.b64decode(stamp["signature"]), canonical_bytes({k: v for k, v in stamp.items() if k != "signature"}))


@pytest.mark.parametrize(("field", "value"), [("expires_at", "2030-01-01T00:00:00Z"), ("nonce", "0" * 32)])
def test_ac2_sign_refuses_an_approved_request_edited_after_approval(tmp_path: Path, field: str, value: str) -> None:
    request_id, identity = _stage(tmp_path, _payload(tmp_path)), _cli_identity(tmp_path)
    assert _gate_cli(tmp_path, "approve", request_id, "--by", "bob", "--identity", str(identity)).exit_code == 0
    approved_path = tmp_path / ".approved" / f"{request_id}.json"
    request = json.loads(approved_path.read_text(encoding="utf-8"))
    request[field] = value
    approved_path.write_text(json.dumps(request, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    result = _gate_cli(tmp_path, "sign", request_id, "--identity", str(identity))
    assert result.exit_code == 2 and "approval_mismatch" in result.output
    assert not (tmp_path / f"{request_id}.bundle.json").exists()


def test_ac3_cli_accept_with_approval_verifies_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    request_id, bundle, trusted = _signed_bundle(tmp_path)
    stamp = tmp_path / ".approved" / f"{request_id}.approval.json"

    def _boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("approval verification must not open a socket")

    monkeypatch.setattr(socket, "socket", _boom)
    result = _accept(tmp_path, bundle, stamp, trusted, REQUESTED_AT)
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "approval_verified"


def test_ac4_cli_refuses_self_approval_unless_overridden(tmp_path: Path) -> None:
    request_id, identity = _stage(tmp_path, _payload(tmp_path)), _cli_identity(tmp_path)
    refused = _gate_cli(tmp_path, "approve", request_id, "--by", "operator", "--identity", str(identity))
    assert refused.exit_code == 2 and "self_approval" in refused.output
    stamp = tmp_path / ".approved" / f"{request_id}.approval.json"
    assert not stamp.exists()
    allowed = _gate_cli(tmp_path, "approve", request_id, "--by", "operator", "--identity", str(identity), "--allow-self-approval")
    assert allowed.exit_code == 0, allowed.output
    assert json.loads(stamp.read_text(encoding="utf-8"))["self_approval_override"] is True
    assert _gate_cli(tmp_path, "sign", request_id, "--identity", str(identity), "--at", REQUESTED_AT.isoformat()).exit_code == 0
    key = _identity()
    trusted = tmp_path / "trusted.json"
    trusted.write_text(json.dumps({key.fingerprint(): key.public_key_b64()}), encoding="utf-8")
    accepted = _accept(tmp_path, tmp_path / f"{request_id}.bundle.json", stamp, trusted, REQUESTED_AT)
    assert accepted.exit_code == 0, accepted.output
    assert accepted.output.strip() == "approval_verified_self"


def test_ac5_accept_refuses_foreign_stamp_and_expired_request_without_logging(tmp_path: Path) -> None:
    request_a, bundle_a, trusted = _signed_bundle(tmp_path)
    stamp_a = tmp_path / ".approved" / f"{request_a}.approval.json"
    _request_b, bundle_b, _trusted_b = _signed_bundle(tmp_path)
    audit = tmp_path / "audit.jsonl"
    before = audit.read_text(encoding="utf-8")
    foreign = _accept(tmp_path, bundle_b, stamp_a, trusted, REQUESTED_AT)
    expired = _accept(tmp_path, bundle_a, stamp_a, trusted, EXPIRES_AT + timedelta(seconds=1))
    assert foreign.exit_code == 2 and "approval_mismatch" in foreign.output
    assert expired.exit_code == 4 and "expired" in expired.output
    assert audit.read_text(encoding="utf-8") == before


def test_ac6_sign_refuses_an_approved_request_without_a_stamp(tmp_path: Path) -> None:
    request_id, identity = _stage(tmp_path, _payload(tmp_path)), _cli_identity(tmp_path)
    assert _gate_cli(tmp_path, "approve", request_id, "--by", "bob", "--identity", str(identity)).exit_code == 0
    (tmp_path / ".approved" / f"{request_id}.approval.json").unlink()
    result = _gate_cli(tmp_path, "sign", request_id, "--identity", str(identity))
    assert result.exit_code == 2 and "approval_missing" in result.output
    assert not (tmp_path / f"{request_id}.bundle.json").exists()


def test_hmac_revocation_does_not_change_the_ed25519_bundle_verifier(
    tmp_path: Path,
) -> None:
    """#934 stays on the HMAC path; bundle revocation uses revoked_fingerprints (#931)."""

    import inspect

    from janus.share.signing import verify_bundle as _verify_bundle

    assert "revoked_key_ids" not in inspect.signature(_verify_bundle).parameters
    log = _audit(tmp_path)
    identity = _identity()
    request = _request()
    request_share(request, tmp_path, log, at=REQUESTED_AT)
    approve(request.id, "reviewer", tmp_path, log, at=REQUESTED_AT)
    signed = sign_approved(
        request.id, identity, tmp_path, log, at=REQUESTED_AT + timedelta(minutes=5)
    )
    verdict = verify_bundle(
        signed, _trusted(identity), now=REQUESTED_AT + timedelta(minutes=5)
    )
    assert verdict.status == "valid"


@pytest.mark.parametrize(
    "bad",
    ["0123456789abcdef", b"0123456789abcdef", ["0123456789ABCDEF"], ["0123456789abcde"], ["0123456789abcdeg"], [7], [None]],
)
def test_verify_bundle_refuses_a_malformed_revoked_fingerprint_set(bad: object) -> None:
    identity = _identity()
    signed = sign_bundle(_request(), identity)
    with pytest.raises(ValueError, match="revoked_fingerprints"):
        verify_bundle(signed, _trusted(identity), now=REQUESTED_AT, revoked_fingerprints=bad)  # type: ignore[arg-type]


def test_verify_bundle_revocation_priority_and_accept_leaves_bundle_unconsumed(tmp_path: Path) -> None:
    from janus.share.flow import accept_file

    identity = _identity()
    request = _request()
    signed = sign_bundle(request, identity)
    trusted = _trusted(identity)
    fingerprint = identity.fingerprint()
    revoked = [fingerprint]
    late = verify_bundle(signed, trusted, now=EXPIRES_AT + timedelta(seconds=1), revoked_fingerprints=revoked)
    assert late.status == "revoked"
    forged = SignedBundle(payload=signed.payload, signer=signed.signer, signature=base64.b64encode(b"\x00" * 64).decode("ascii"))
    assert verify_bundle(forged, trusted, now=REQUESTED_AT, revoked_fingerprints=revoked).status == "invalid_signature"
    untrusted = verify_bundle(signed, {"deadbeefdeadbeef": identity.public_key_bytes()}, now=REQUESTED_AT, revoked_fingerprints=revoked)
    assert untrusted.status == "unknown_signer"
    assert verify_bundle(signed, trusted, now=REQUESTED_AT, revoked_fingerprints=[]).status == "valid"
    log = _audit(tmp_path)
    path = tmp_path / "signed.bundle.json"
    path.write_text(json.dumps(signed.to_dict()), encoding="utf-8")
    denied = accept(signed, trusted, log, now=REQUESTED_AT, revoked_fingerprints=revoked)
    assert denied.status == "revoked" and fingerprint in denied.reason
    assert identity.public_key_b64() not in denied.reason
    assert accept_file(path, trusted, log, now=REQUESTED_AT, revoked_fingerprints=revoked).status == "revoked"
    assert not (tmp_path / "audit.jsonl").exists()
    other = sign_bundle(_request(), identity)
    assert accept(other, trusted, log, now=REQUESTED_AT, revoked_fingerprints=[]).status == "valid"
    assert accept_file(path, trusted, log, now=REQUESTED_AT, revoked_fingerprints=["0" * 16]).status == "valid"
    accepted = [event for event in _events(tmp_path) if event["event"] == "accepted"]
    assert [event["detail"] for event in accepted] == [other.payload["nonce"], request.nonce]


def test_cli_gate_accept_revoked_exits_4_without_writing_and_accepts_later(tmp_path: Path) -> None:
    request_id, bundle, trusted = _signed_bundle(tmp_path)
    audit = tmp_path / "audit.jsonl"
    before = audit.read_text(encoding="utf-8")
    revoked = tmp_path / "revoked.json"
    revoked.write_text(json.dumps([_identity().fingerprint()]), encoding="utf-8")
    empty = tmp_path / "empty-revoked.json"
    empty.write_text("[]", encoding="utf-8")
    common = ["share", "gate", "accept", str(bundle), "--trusted", str(trusted), "--audit-log", str(audit), "--now", REQUESTED_AT.isoformat()]
    stamp = tmp_path / ".approved" / f"{request_id}.approval.json"
    refused = runner.invoke(app, [*common, "--revoked", str(revoked), "--approval", str(stamp)])
    assert refused.exit_code == 4
    assert refused.output.startswith("revoked: ") and _identity().fingerprint() in refused.output
    assert "approval_verified" not in refused.output
    assert audit.read_text(encoding="utf-8") == before
    accepted = runner.invoke(app, [*common, "--revoked", str(empty)])
    assert accepted.exit_code == 0 and accepted.output.strip() == "valid"
    replayed = runner.invoke(app, [*common, "--revoked", str(empty)])
    assert replayed.exit_code == 4 and replayed.output.startswith("replayed")


@pytest.mark.parametrize("content", [None, "{not json", '{"a": 1}', "[1]", '["0123456789ABCDEF"]', '["0123456789abcde"]', '["0123456789abcdeg"]'])
def test_cli_gate_accept_refuses_a_bad_revoked_file_with_exit_2(tmp_path: Path, content: str | None) -> None:
    _request_id, bundle, trusted = _signed_bundle(tmp_path)
    audit = tmp_path / "audit.jsonl"
    before = audit.read_text(encoding="utf-8")
    revoked = tmp_path / "revoked.json"
    if content is not None:
        revoked.write_text(content, encoding="utf-8")
    result = runner.invoke(
        app,
        ["share", "gate", "accept", str(bundle), "--trusted", str(trusted), "--audit-log", str(audit), "--now", REQUESTED_AT.isoformat(), "--revoked", str(revoked)],
    )
    assert result.exit_code == 2
    assert "revoked" in result.output
    assert audit.read_text(encoding="utf-8") == before


def test_cli_gate_accept_refuses_an_oversized_revoked_file_without_writing(tmp_path: Path) -> None:
    _request_id, bundle, trusted = _signed_bundle(tmp_path)
    audit = tmp_path / "audit.jsonl"
    before = audit.read_text(encoding="utf-8")
    revoked = tmp_path / "revoked.json"
    revoked.write_bytes(b"[" + b" " * (1024 * 1024) + b"]")
    result = runner.invoke(
        app,
        ["share", "gate", "accept", str(bundle), "--trusted", str(trusted), "--audit-log", str(audit), "--now", REQUESTED_AT.isoformat(), "--revoked", str(revoked)],
    )
    assert result.exit_code == 2
    assert "revoked" in result.output and "size limit" in result.output
    assert audit.read_text(encoding="utf-8") == before


def test_cli_gate_accept_accepts_a_revoked_file_at_the_cap(tmp_path: Path) -> None:
    _request_id, bundle, trusted = _signed_bundle(tmp_path)
    audit = tmp_path / "audit.jsonl"
    before = audit.read_text(encoding="utf-8")
    content = json.dumps([_identity().fingerprint()])
    revoked = tmp_path / "revoked-cap.json"
    revoked.write_text(content + " " * (1024 * 1024 - len(content)), encoding="utf-8")
    assert revoked.stat().st_size == 1024 * 1024
    result = runner.invoke(
        app,
        ["share", "gate", "accept", str(bundle), "--trusted", str(trusted), "--audit-log", str(audit), "--now", REQUESTED_AT.isoformat(), "--revoked", str(revoked)],
    )
    assert result.exit_code == 4
    assert result.output.startswith("revoked: ")
    assert audit.read_text(encoding="utf-8") == before
