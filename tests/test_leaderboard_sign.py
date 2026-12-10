"""Detached Ed25519 signatures for published leaderboards."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.leaderboard_sign import (
    SIGNATURE_ALGORITHM,
    SIGNATURE_VERSION,
    LeaderboardSignatureError,
    decode_public_key,
    load_signature,
    sign_leaderboard,
    verify_leaderboard,
    write_signature,
)
from janus.share.keys import Identity

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "core/janus/eval/packs/beliefbench_core.json"
runner = CliRunner()


def _identity(seed: int = 7) -> Identity:
    return Identity.from_seed(bytes([seed]) * 32)


def test_a_signature_verifies_with_the_matching_public_key() -> None:
    identity = _identity()
    envelope = sign_leaderboard(b"# leaderboard\n", identity)
    verify_leaderboard(b"# leaderboard\n", envelope, identity.public_key_b64())


def test_the_envelope_names_its_version_algorithm_and_digest() -> None:
    envelope = sign_leaderboard(b"body", _identity())
    assert envelope["version"] == SIGNATURE_VERSION
    assert envelope["algorithm"] == SIGNATURE_ALGORITHM
    assert envelope["key_id"] == _identity().fingerprint()
    assert len(envelope["markdown_sha256"]) == 64


def test_tampered_markdown_is_refused() -> None:
    identity = _identity()
    envelope = sign_leaderboard(b"body", identity)
    with pytest.raises(LeaderboardSignatureError) as excinfo:
        verify_leaderboard(b"body ", envelope, identity.public_key_b64())
    assert "markdown_sha256" in str(excinfo.value)


def test_another_key_is_refused() -> None:
    envelope = sign_leaderboard(b"body", _identity(1))
    with pytest.raises(LeaderboardSignatureError) as excinfo:
        verify_leaderboard(b"body", envelope, _identity(2).public_key_b64())
    assert "key_id" in str(excinfo.value)


def test_a_swapped_signature_is_refused() -> None:
    identity = _identity()
    envelope = sign_leaderboard(b"body", identity)
    envelope["signature"] = sign_leaderboard(b"other", identity)["signature"]
    with pytest.raises(LeaderboardSignatureError):
        verify_leaderboard(b"body", envelope, identity.public_key_b64())


def test_a_missing_field_is_named() -> None:
    identity = _identity()
    envelope = sign_leaderboard(b"body", identity)
    del envelope["signature"]
    with pytest.raises(LeaderboardSignatureError) as excinfo:
        verify_leaderboard(b"body", envelope, identity.public_key_b64())
    assert "signature" in str(excinfo.value)


def test_a_public_key_must_be_thirty_two_bytes() -> None:
    with pytest.raises(LeaderboardSignatureError):
        decode_public_key(base64.b64encode(b"short").decode("ascii"))
    with pytest.raises(LeaderboardSignatureError):
        decode_public_key("not base64!")


def test_signature_round_trips_through_the_file(tmp_path: Path) -> None:
    identity = _identity()
    envelope = sign_leaderboard(b"body", identity)
    path = write_signature(tmp_path / "out.sig.json", envelope)
    loaded = load_signature(path)
    verify_leaderboard(b"body", loaded, identity.public_key_b64())


def test_load_signature_rejects_a_bad_version(tmp_path: Path) -> None:
    identity = _identity()
    envelope = sign_leaderboard(b"body", identity)
    envelope["version"] = "leaderboard-signature-v0"
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(LeaderboardSignatureError):
        load_signature(path)


def _manifest(tmp_path: Path) -> Path:
    path = tmp_path / "manifest.json"
    result = runner.invoke(
        app, ["eval", "beliefbench", "--pack", str(PACK), "--manifest", str(path)]
    )
    assert result.exit_code == 0, result.output + result.stderr
    return path


def test_the_cli_signs_and_verifies_the_exact_bytes(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    identity = Identity.load_or_create(tmp_path / "identity" / "ed25519.pem")
    out = tmp_path / "leaderboard.md"

    signed = runner.invoke(
        app,
        [
            "eval",
            "leaderboard",
            "--pack",
            str(PACK),
            "--manifest",
            str(manifest),
            "--out",
            str(out),
            "--sign-key",
            str(tmp_path / "identity" / "ed25519.pem"),
        ],
    )
    assert signed.exit_code == 0, signed.output + signed.stderr
    signature = Path(f"{out}.sig.json")
    assert signature.exists()
    assert f"signature {signature}" in signed.output

    verified = runner.invoke(
        app,
        [
            "eval",
            "verify-leaderboard",
            "--leaderboard",
            str(out),
            "--signature",
            str(signature),
            "--public-key",
            identity.public_key_b64(),
        ],
    )
    assert verified.exit_code == 0, verified.output + verified.stderr
    assert "verified" in verified.output

    out.write_text(out.read_text(encoding="utf-8") + "\nedited\n", encoding="utf-8")
    tampered = runner.invoke(
        app,
        [
            "eval",
            "verify-leaderboard",
            "--leaderboard",
            str(out),
            "--signature",
            str(signature),
            "--public-key",
            identity.public_key_b64(),
        ],
    )
    assert tampered.exit_code == 1
    assert "leaderboard signature" in tampered.stderr


def test_the_cli_writes_no_signature_without_the_flag(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    out = tmp_path / "leaderboard.md"
    result = runner.invoke(
        app,
        [
            "eval",
            "leaderboard",
            "--pack",
            str(PACK),
            "--manifest",
            str(manifest),
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    assert not Path(f"{out}.sig.json").exists()
