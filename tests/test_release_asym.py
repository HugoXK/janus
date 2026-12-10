from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.release_asym import (
    ASYMMETRIC_ALGORITHM,
    ASYMMETRIC_SIGNATURE_NAME,
    AsymmetricSignatureError,
    key_id_for_public_key,
    read_private_key,
    read_public_key,
    sign_manifest_bytes,
    verify_manifest_bytes,
    write_signature,
)

pytestmark = pytest.mark.skipif(
    shutil.which("openssl") is None, reason="openssl is needed to generate a test key"
)


@pytest.fixture(scope="module")
def keys(tmp_path_factory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("rsa")
    private = root / "release.pem"
    public = root / "release.pub.pem"
    subprocess.run(
        [
            "openssl",
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:2048",
            "-out",
            str(private),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "rsa", "-pubout", "-in", str(private), "-out", str(public)],
        check=True,
        capture_output=True,
    )
    return private, public


def test_a_round_trip_signature_verifies(keys) -> None:
    private, public = keys
    manifest = b'{"manifest_version": 1}\n'

    envelope = sign_manifest_bytes(manifest, private)

    assert envelope["algorithm"] == ASYMMETRIC_ALGORITHM
    assert envelope["key_id"] == key_id_for_public_key(public)
    verify_manifest_bytes(manifest, envelope, public)


def test_one_changed_manifest_byte_fails(keys) -> None:
    private, public = keys
    envelope = sign_manifest_bytes(b"original", private)

    with pytest.raises(AsymmetricSignatureError, match="signature invalid"):
        verify_manifest_bytes(b"changed!", envelope, public)


def test_a_different_key_cannot_verify(keys, tmp_path: Path) -> None:
    private, _public = keys
    other = tmp_path / "other.pem"
    other_public = tmp_path / "other.pub.pem"
    subprocess.run(
        [
            "openssl",
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:2048",
            "-out",
            str(other),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "rsa", "-pubout", "-in", str(other), "-out", str(other_public)],
        check=True,
        capture_output=True,
    )
    envelope = sign_manifest_bytes(b"payload", private)

    with pytest.raises(AsymmetricSignatureError, match="signature invalid"):
        verify_manifest_bytes(b"payload", envelope, other_public)


def test_a_non_rsa_key_is_refused_by_name(tmp_path: Path) -> None:
    ec = tmp_path / "ec.pem"
    subprocess.run(
        [
            "openssl",
            "genpkey",
            "-algorithm",
            "EC",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-out",
            str(ec),
        ],
        check=True,
        capture_output=True,
    )

    with pytest.raises(AsymmetricSignatureError, match="not an RSA private key"):
        read_private_key(ec)


def test_an_unsupported_algorithm_is_bad_input(keys) -> None:
    _, public = keys

    with pytest.raises(AsymmetricSignatureError, match="unsupported asymmetric algorithm"):
        verify_manifest_bytes(b"x", {"algorithm": "ed25519", "signature": "x"}, public)


def test_public_and_private_keys_agree(keys) -> None:
    private, public = keys

    modulus, exponent, _ = read_private_key(private)

    assert read_public_key(public) == (modulus, exponent)


def _write_dist_and_manifest(tmp_path: Path) -> tuple[Path, Path]:
    dist = tmp_path / "dist"
    dist.mkdir()
    sbom = dist / "SBOM.json"
    sbom.write_text("{}\n", encoding="utf-8")
    wheel = dist / "janus.whl"
    wheel.write_bytes(b"wheel")
    artifacts = [
        {
            "path": path.name,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "bytes": path.stat().st_size,
        }
        for path in (sbom, wheel)
    ]
    manifest = tmp_path / "MANIFEST.json"
    manifest.write_text(
        json.dumps(
            {
                "manifest_version": 1,
                "versions": {"tag": "v0.2.0"},
                "sbom": {
                    "path": "SBOM.json",
                    "sha256": hashlib.sha256(sbom.read_bytes()).hexdigest(),
                },
                "artifacts": artifacts,
            },
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return dist, manifest


def test_cli_signs_and_verifies_a_manifest(keys, tmp_path: Path) -> None:
    private, public = keys
    dist, manifest = _write_dist_and_manifest(tmp_path)
    signature = tmp_path / ASYMMETRIC_SIGNATURE_NAME
    runner = CliRunner()

    signed = runner.invoke(
        app,
        ["release", "sign-asym", "--manifest", str(manifest), "--key", str(private), "--out", str(signature)],
    )
    assert signed.exit_code == 0, signed.output
    assert signature.exists()

    verified = runner.invoke(
        app,
        [
            "release",
            "verify",
            "--dist",
            str(dist),
            "--manifest",
            str(manifest),
            "--sig-asym",
            str(signature),
            "--public-key",
            str(public),
        ],
    )
    assert verified.exit_code == 0, verified.output

    manifest.write_text(manifest.read_text(encoding="utf-8") + " ", encoding="utf-8")
    tampered = runner.invoke(
        app,
        [
            "release",
            "verify",
            "--dist",
            str(dist),
            "--manifest",
            str(manifest),
            "--sig-asym",
            str(signature),
            "--public-key",
            str(public),
            "--json",
        ],
    )
    assert tampered.exit_code == 1
    report = json.loads(tampered.output)
    assert report["ok"] is False
    assert any("asymmetric signature invalid" in line for line in report["errors"])


def test_cli_requires_a_public_key_for_an_asymmetric_signature(keys, tmp_path: Path) -> None:
    private, _public = keys
    dist, manifest = _write_dist_and_manifest(tmp_path)
    signature = tmp_path / ASYMMETRIC_SIGNATURE_NAME
    write_signature(manifest, signature, private_key=private)

    result = CliRunner().invoke(
        app,
        [
            "release",
            "verify",
            "--dist",
            str(dist),
            "--manifest",
            str(manifest),
            "--sig-asym",
            str(signature),
        ],
    )

    assert result.exit_code == 2
    assert "--public-key" in result.output
