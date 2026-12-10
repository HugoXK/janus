"""Ed25519 audit anchors: a checkpoint an operator can publish.

The hash chain proves internal consistency. These tests cover the separate
claim: a signed head that a verifier can check with only a public key.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.audit import AuditChain, AuditCheckpoint, AuditError
from janus.memory.audit_sign import (
    ANCHOR_VERSION,
    CheckpointSignatureError,
    canonical_bytes,
    read_anchor,
    sign_checkpoint,
    verify_checkpoint_anchor,
    write_anchor,
)
from janus.memory.store import JanusStore

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
runner = CliRunner()
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _plain(text: str) -> str:
    return _ANSI.sub("", text)


def _keys(tmp_path: Path) -> tuple[Path, Path]:
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "audit.pem"
    public = tmp_path / "audit.pub.pem"
    private.write_bytes(
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    public.write_bytes(
        key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    return private, public


def _checkpoint() -> AuditCheckpoint:
    return AuditCheckpoint(count=3, head_seq=3, head_hash="a" * 64)


def _chain(db: Path, minutes: int = 3) -> None:
    store = JanusStore(str(db))
    chain = AuditChain(store)
    for minute in range(minutes):
        chain.append(
            "override",
            f"p-{minute}",
            {"reason": "manual", "minute": minute},
            recorded_at=T0 + timedelta(minutes=minute),
        )
    store.close()


def test_signed_anchor_round_trips(tmp_path: Path) -> None:
    private, public = _keys(tmp_path)
    anchor = sign_checkpoint(_checkpoint(), private, key_id="release-2026")
    assert anchor["version"] == ANCHOR_VERSION
    assert anchor["algorithm"] == "ed25519"
    assert anchor["key_id"] == "release-2026"
    assert verify_checkpoint_anchor(anchor, public) == _checkpoint()


def test_a_tampered_checkpoint_is_refused(tmp_path: Path) -> None:
    private, public = _keys(tmp_path)
    anchor = sign_checkpoint(_checkpoint(), private)
    anchor["checkpoint"]["head_hash"] = "b" * 64
    with pytest.raises(CheckpointSignatureError) as excinfo:
        verify_checkpoint_anchor(anchor, public)
    assert excinfo.value.code == "anchor_signature_mismatch"


def test_another_public_key_is_refused(tmp_path: Path) -> None:
    private, _ = _keys(tmp_path)
    other = Ed25519PrivateKey.generate().public_key()
    public = tmp_path / "other.pub.pem"
    public.write_bytes(
        other.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    anchor = sign_checkpoint(_checkpoint(), private)
    with pytest.raises(CheckpointSignatureError) as excinfo:
        verify_checkpoint_anchor(anchor, public)
    assert excinfo.value.code == "anchor_signature_mismatch"


def test_an_unknown_algorithm_is_refused_by_name(tmp_path: Path) -> None:
    private, public = _keys(tmp_path)
    anchor = sign_checkpoint(_checkpoint(), private)
    anchor["algorithm"] = "rsa-sha256"
    with pytest.raises(CheckpointSignatureError) as excinfo:
        verify_checkpoint_anchor(anchor, public)
    assert excinfo.value.code == "anchor_algorithm_unsupported"


def test_a_malformed_signature_is_a_typed_error(tmp_path: Path) -> None:
    _, public = _keys(tmp_path)
    anchor = {
        "version": ANCHOR_VERSION,
        "algorithm": "ed25519",
        "key_id": "k",
        "signed_at": T0.isoformat(),
        "checkpoint": _checkpoint().as_dict(),
        "signature": "not base64!",
    }
    with pytest.raises(CheckpointSignatureError) as excinfo:
        verify_checkpoint_anchor(anchor, public)
    assert "base64" in str(excinfo.value)


def test_a_raw_seed_key_round_trips(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    private = tmp_path / "audit.seed"
    private.write_bytes(seed)
    public = tmp_path / "audit.pub"
    public.write_bytes(
        key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    )
    anchor = sign_checkpoint(_checkpoint(), private)
    assert verify_checkpoint_anchor(anchor, public) == _checkpoint()


def test_read_anchor_refuses_oversized_files(tmp_path: Path) -> None:
    target = tmp_path / "huge.json"
    target.write_bytes(b"{" + b" " * (64 * 1024) + b"}")
    with pytest.raises(CheckpointSignatureError):
        read_anchor(target)


def test_the_canonical_body_covers_every_signed_field(tmp_path: Path) -> None:
    private, public = _keys(tmp_path)
    anchor = sign_checkpoint(_checkpoint(), private, key_id="k1")
    body = {field: anchor[field] for field in ("version", "algorithm", "key_id", "signed_at", "checkpoint")}
    assert json.loads(canonical_bytes(body)) == body
    anchor["signed_at"] = "2020-01-01T00:00:00+00:00"
    with pytest.raises(CheckpointSignatureError):
        verify_checkpoint_anchor(anchor, public)


def test_checkpoint_from_file_refuses_a_signed_anchor(tmp_path: Path) -> None:
    private, _ = _keys(tmp_path)
    anchor = sign_checkpoint(_checkpoint(), private)
    target = tmp_path / "anchor.json"
    write_anchor(anchor, target)
    with pytest.raises(AuditError, match="signed anchor"):
        AuditChain.checkpoint_from_file(target)


def test_checkpoint_from_file_refuses_an_anchor_without_its_signature(tmp_path: Path) -> None:
    private, _ = _keys(tmp_path)
    anchor = sign_checkpoint(_checkpoint(), private)
    anchor.pop("signature")
    target = tmp_path / "stripped.json"
    write_anchor(anchor, target)
    with pytest.raises(AuditError, match="signed anchor"):
        AuditChain.checkpoint_from_file(target)


def test_cli_checkpoint_and_verify_round_trip(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, public = _keys(tmp_path)
    anchor = tmp_path / "anchor.json"

    signed = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(anchor),
            "--key",
            str(private),
            "--key-id",
            "release",
            "--json",
        ],
    )
    assert signed.exit_code == 0, signed.output
    payload = json.loads(_plain(signed.output))
    assert payload["status"] == "signed"
    assert payload["count"] == 3
    assert payload["key_id"] == "release"

    verified = runner.invoke(
        app,
        [
            "audit",
            "verify",
            "--db",
            str(db),
            "--checkpoint",
            str(anchor),
            "--public-key",
            str(public),
            "--json",
        ],
    )
    assert verified.exit_code == 0, verified.output
    assert json.loads(_plain(verified.output))["status"] == "ok"


def test_cli_verify_refuses_a_tampered_anchor(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, public = _keys(tmp_path)
    anchor = tmp_path / "anchor.json"
    runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(anchor),
            "--key",
            str(private),
        ],
    )
    raw = json.loads(anchor.read_text())
    raw["checkpoint"]["head_hash"] = "b" * 64
    anchor.write_text(json.dumps(raw))

    verified = runner.invoke(
        app,
        [
            "audit",
            "verify",
            "--db",
            str(db),
            "--checkpoint",
            str(anchor),
            "--public-key",
            str(public),
        ],
    )
    assert verified.exit_code == 1
    assert "signature" in _plain(verified.output).lower()


def test_cli_verify_refuses_a_signed_anchor_without_a_public_key(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, _ = _keys(tmp_path)
    anchor = tmp_path / "anchor.json"
    signed = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(anchor),
            "--key",
            str(private),
        ],
    )
    assert signed.exit_code == 0, signed.output
    raw = json.loads(anchor.read_text())
    raw["signature"] = "not-even-base64!!"
    anchor.write_text(json.dumps(raw))

    verified = runner.invoke(
        app,
        ["audit", "verify", "--db", str(db), "--checkpoint", str(anchor)],
    )
    assert verified.exit_code == 1
    text = _plain(verified.output)
    assert "signed anchor" in text
    assert "--public-key" in text
    assert "audit chain OK" not in text


def test_cli_verify_refuses_an_anchor_whose_signature_was_deleted(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, _ = _keys(tmp_path)
    anchor = tmp_path / "anchor.json"
    signed = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(anchor),
            "--key",
            str(private),
        ],
    )
    assert signed.exit_code == 0, signed.output
    raw = json.loads(anchor.read_text())
    raw.pop("signature")
    anchor.write_text(json.dumps(raw))

    verified = runner.invoke(
        app,
        ["audit", "verify", "--db", str(db), "--checkpoint", str(anchor)],
    )
    assert verified.exit_code == 1
    text = _plain(verified.output)
    assert "signed anchor" in text
    assert "--public-key" in text
    assert "audit chain OK" not in text


def test_cli_anchor_re_signs_a_signed_anchor(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, _ = _keys(tmp_path)
    rotated = tmp_path / "rotated.pem"
    rotated_public = tmp_path / "rotated.pub.pem"
    rotated_key = Ed25519PrivateKey.generate()
    rotated.write_bytes(
        rotated_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    rotated_public.write_bytes(
        rotated_key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    first = tmp_path / "anchor.json"
    second = tmp_path / "anchor2.json"
    signed = runner.invoke(
        app,
        [
            "audit",
            "checkpoint",
            "--db",
            str(db),
            "--out",
            str(first),
            "--key",
            str(private),
        ],
    )
    assert signed.exit_code == 0, signed.output

    resigned = runner.invoke(
        app,
        [
            "audit",
            "anchor",
            "--source",
            str(first),
            "--out",
            str(second),
            "--key",
            str(rotated),
            "--key-id",
            "rotated-2026",
        ],
    )
    assert resigned.exit_code == 0, resigned.output
    original = read_anchor(first)
    rotated_anchor = read_anchor(second)
    assert rotated_anchor["checkpoint"] == original["checkpoint"]
    assert rotated_anchor["key_id"] != original["key_id"]
    verified_checkpoint = verify_checkpoint_anchor(rotated_anchor, rotated_public)
    assert verified_checkpoint == AuditCheckpoint(
        count=original["checkpoint"]["count"],
        head_seq=original["checkpoint"]["head_seq"],
        head_hash=original["checkpoint"]["head_hash"],
    )


def test_cli_anchor_resigns_an_export(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _chain(db)
    private, public = _keys(tmp_path)
    export = tmp_path / "export.json"
    anchor = tmp_path / "anchor.json"

    exported = runner.invoke(
        app, ["audit", "export", "--db", str(db), "--out", str(export)]
    )
    assert exported.exit_code == 0, exported.output

    signed = runner.invoke(
        app,
        [
            "audit",
            "anchor",
            "--source",
            str(export),
            "--out",
            str(anchor),
            "--key",
            str(private),
        ],
    )
    assert signed.exit_code == 0, signed.output
    assert verify_checkpoint_anchor(read_anchor(anchor), public).count == 3


def test_cli_checkpoint_requires_a_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JANUS_AUDIT_KEY", raising=False)
    db = tmp_path / "janus.db"
    _chain(db)
    result = runner.invoke(
        app,
        ["audit", "checkpoint", "--db", str(db), "--out", str(tmp_path / "a.json")],
    )
    assert result.exit_code != 0
    assert "JANUS_AUDIT_KEY" in _plain(result.output)
