"""Signing (``MANIFEST.sig``) and its install-side check.

The signature is an HMAC over the manifest *file bytes*, using the envelope
fields of :mod:`janus.share.signing`. These tests pin three things the card
treats as one decision: the signature is deterministic, it never outlives a
changed manifest, and a missing key fails closed before anything is written.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.release import (
    DEFAULT_KEY_ENV,
    MANIFEST_NAME,
    SIGNATURE_ALGORITHM,
    SIGNATURE_NAME,
    ReleaseError,
    read_signing_key,
    sign_manifest_bytes,
    verify_dist,
    write_manifest,
    write_signature,
)

runner = CliRunner()

KEY = "test-only-hmac-key"
KEY_ENV = DEFAULT_KEY_ENV


def make_root(tmp_path: Path, version: str = "0.2.0") -> Path:
    root = tmp_path / "root"
    (root / "core" / "janus").mkdir(parents=True)
    (root / "dsh-plugin").mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "janus"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / "core" / "janus" / "__init__.py").write_text(
        f'__version__ = "{version}"\n', encoding="utf-8"
    )
    (root / "dsh-plugin" / "package.json").write_text(
        json.dumps({"name": "janus-plugin", "version": version}), encoding="utf-8"
    )
    (root / "dsh-plugin" / "package-lock.json").write_text(
        json.dumps(
            {"name": "janus-plugin", "version": version, "packages": {"": {"version": version}}}
        ),
        encoding="utf-8",
    )
    return root


def make_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "janus-0.2.0-py3-none-any.whl").write_bytes(b"PK\x03\x04wheel-bytes")
    (dist / "janus-0.2.0.tar.gz").write_bytes(b"\x1f\x8b sdist bytes")
    (dist / "SBOM.json").write_text(
        json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.5"}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return dist


def signed(tmp_path: Path) -> tuple[Path, Path, Path, Path, bytes]:
    """A tree with ``MANIFEST.json`` and ``MANIFEST.sig`` already written."""

    root = make_root(tmp_path)
    dist = make_dist(tmp_path)
    manifest = dist / MANIFEST_NAME
    write_manifest(dist, manifest, root=root)
    key = KEY.encode("utf-8")
    signature = dist / SIGNATURE_NAME
    write_signature(manifest, signature, key=key, key_id="test")
    return root, dist, manifest, signature, key


def test_read_signing_key_reports_the_variable_not_the_value() -> None:
    with pytest.raises(ReleaseError) as excinfo:
        read_signing_key(KEY_ENV, environ={})
    assert str(excinfo.value) == f"{KEY_ENV} is not set"

    with pytest.raises(ReleaseError):
        read_signing_key(KEY_ENV, environ={KEY_ENV: ""})

    assert read_signing_key(KEY_ENV, environ={KEY_ENV: KEY}) == KEY.encode("utf-8")


def test_signature_is_deterministic_and_uses_the_share_envelope_fields() -> None:
    payload = {"artifacts": [], "manifest_version": 1}
    body = b'{"x": 1}\n'
    first = sign_manifest_bytes(body, KEY.encode("utf-8"), key_id="test")
    second = sign_manifest_bytes(body, KEY.encode("utf-8"), key_id="test")

    assert first == second
    assert set(first) == {"algorithm", "digest", "key_id"}
    assert first["algorithm"] == SIGNATURE_ALGORITHM == "hmac-sha256"
    assert first["key_id"] == "test"
    assert len(first["digest"]) == 64
    assert KEY not in json.dumps(first)
    assert payload  # the helper signs bytes, it does not rebuild the manifest


def test_writing_the_signature_twice_is_byte_identical(tmp_path: Path) -> None:
    _, dist, manifest, signature, key = signed(tmp_path)
    first = signature.read_bytes()
    write_signature(manifest, signature, key=key, key_id="test")
    assert signature.read_bytes() == first


def test_signature_over_the_manifest_verifies(tmp_path: Path) -> None:
    _, dist, manifest, signature, key = signed(tmp_path)
    report = verify_dist(dist, manifest, signature_path=signature, key=key)
    assert report["ok"] is True
    assert report["errors"] == []


def test_changed_manifest_bytes_invalidate_the_signature_but_not_the_artifacts(
    tmp_path: Path,
) -> None:
    _, dist, manifest, signature, key = signed(tmp_path)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["versions"]["tag"] = "v9.9.9"
    manifest.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    report = verify_dist(dist, manifest, signature_path=signature, key=key)
    # The artifacts are untouched: the only failing item must be the signature.
    assert all(entry["ok"] for entry in report["artifacts"])
    assert report["ok"] is False
    assert any(error.startswith("signature invalid:") for error in report["errors"])


def test_a_different_key_is_reported_as_signature_invalid(tmp_path: Path) -> None:
    _, dist, manifest, signature, _ = signed(tmp_path)
    report = verify_dist(dist, manifest, signature_path=signature, key=b"some-other-key")
    assert report["ok"] is False
    assert any(error.startswith("signature invalid:") for error in report["errors"])
    assert "some-other-key" not in json.dumps(report)


def test_verification_refuses_an_unsupported_algorithm(tmp_path: Path) -> None:
    _, dist, manifest, signature, key = signed(tmp_path)
    payload = json.loads(signature.read_text(encoding="utf-8"))
    payload["algorithm"] = "rsa-pss"
    signature.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")

    with pytest.raises(ReleaseError) as excinfo:
        verify_dist(dist, manifest, signature_path=signature, key=key)
    assert "unsupported signature algorithm" in str(excinfo.value)


def test_missing_signature_file_fails_closed(tmp_path: Path) -> None:
    _, dist, manifest, signature, key = signed(tmp_path)
    signature.unlink()
    with pytest.raises(ReleaseError) as excinfo:
        verify_dist(dist, manifest, signature_path=signature, key=key)
    assert f"missing: {signature}" in str(excinfo.value)


@pytest.mark.parametrize(
    "digest",
    [
        "\u00fc" * 64,  # non-ASCII: hmac.compare_digest raises TypeError on this
        "A" * 64,  # uppercase hex is not the shape verify_dist writes
        "0" * 63,
        "0" * 65,
        "z" * 64,
        "",
    ],
)
def test_a_malformed_digest_is_bad_input_not_a_crash(tmp_path: Path, digest: str) -> None:
    """A crafted digest reaches ReleaseError (exit 2), never a TypeError traceback."""

    _, dist, manifest, signature, key = signed(tmp_path)
    payload = json.loads(signature.read_text(encoding="utf-8"))
    payload["digest"] = digest
    signature.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")

    with pytest.raises(ReleaseError) as excinfo:
        verify_dist(dist, manifest, signature_path=signature, key=key)
    assert "digest is not a 64-character lowercase hex sha256" in str(excinfo.value)
    assert KEY not in str(excinfo.value)


def test_cli_sign_without_a_key_exits_two_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_root(tmp_path)
    dist = make_dist(tmp_path)
    out = dist / MANIFEST_NAME
    monkeypatch.delenv(KEY_ENV, raising=False)

    result = runner.invoke(
        app,
        [
            "release",
            "manifest",
            "--dist",
            str(dist),
            "--out",
            str(out),
            "--root",
            str(root),
            "--sign",
        ],
    )

    assert result.exit_code == 2
    assert f"{KEY_ENV} is not set" in result.output
    assert not out.exists()
    assert not (dist / SIGNATURE_NAME).exists()


def test_cli_sign_writes_the_signature_and_never_echoes_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_root(tmp_path)
    dist = make_dist(tmp_path)
    out = dist / MANIFEST_NAME
    monkeypatch.setenv(KEY_ENV, KEY)

    result = runner.invoke(
        app,
        [
            "release",
            "manifest",
            "--dist",
            str(dist),
            "--out",
            str(out),
            "--root",
            str(root),
            "--sign",
        ],
    )

    assert result.exit_code == 0, result.output
    signature = dist / SIGNATURE_NAME
    assert signature.exists()
    assert KEY not in result.output
    assert KEY not in signature.read_text(encoding="utf-8")
    payload = json.loads(signature.read_text(encoding="utf-8"))
    assert payload["algorithm"] == SIGNATURE_ALGORITHM
    assert payload["key_id"] == "default"
    assert KEY not in json.dumps(payload)


def test_cli_without_sign_leaves_no_signature(tmp_path: Path) -> None:
    root = make_root(tmp_path)
    dist = make_dist(tmp_path)
    out = dist / MANIFEST_NAME

    result = runner.invoke(
        app,
        ["release", "manifest", "--dist", str(dist), "--out", str(out), "--root", str(root)],
    )

    assert result.exit_code == 0, result.output
    assert out.exists()
    assert not (dist / SIGNATURE_NAME).exists()


def test_cli_verify_with_a_valid_signature_is_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, dist, manifest, signature, _ = signed(tmp_path)
    monkeypatch.setenv(KEY_ENV, KEY)

    result = runner.invoke(
        app,
        [
            "release",
            "verify",
            "--dist",
            str(dist),
            "--manifest",
            str(manifest),
            "--sig",
            str(signature),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "ok true" in result.output


def test_cli_verify_reports_a_tampered_manifest_as_signature_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, dist, manifest, signature, _ = signed(tmp_path)
    monkeypatch.setenv(KEY_ENV, KEY)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["sbom"]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "release",
            "verify",
            "--dist",
            str(dist),
            "--manifest",
            str(manifest),
            "--sig",
            str(signature),
            "--json",
        ],
    )

    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert any(error.startswith("signature invalid:") for error in report["errors"])
    assert any(error.startswith("sbom mismatch:") for error in report["errors"])


def test_cli_verify_with_a_signature_and_no_key_exits_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, dist, manifest, signature, _ = signed(tmp_path)
    monkeypatch.delenv(KEY_ENV, raising=False)

    result = runner.invoke(
        app,
        [
            "release",
            "verify",
            "--dist",
            str(dist),
            "--manifest",
            str(manifest),
            "--sig",
            str(signature),
        ],
    )

    assert result.exit_code == 2
    assert f"{KEY_ENV} is not set" in result.output


def test_cli_verify_reports_a_crafted_digest_as_bad_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seat-2 repro: a non-ASCII digest used to be rc 1 + TypeError traceback."""

    _, dist, manifest, signature, _ = signed(tmp_path)
    monkeypatch.setenv(KEY_ENV, KEY)
    payload = json.loads(signature.read_text(encoding="utf-8"))
    payload["digest"] = "\u00fc" * 64
    signature.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "release",
            "verify",
            "--dist",
            str(dist),
            "--manifest",
            str(manifest),
            "--sig",
            str(signature),
            "--json",
        ],
    )

    assert result.exit_code == 2, result.output
    assert "error: invalid signature:" in result.output
    assert "digest is not a 64-character lowercase hex sha256" in result.output
    assert "Traceback" not in result.output
    assert "TypeError" not in result.output


REPO_ROOT = Path(__file__).resolve().parents[1]
SIGN_SCRIPT = REPO_ROOT / "scripts" / "sign-manifest.py"


def run_sign_script(args: list[str], key: str | None = KEY) -> subprocess.CompletedProcess[str]:
    """Run the workflow's signing script the way the workflow does: isolated."""

    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if key is not None:
        environment[KEY_ENV] = key
    return subprocess.run(
        [sys.executable, "-I", str(SIGN_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=environment,
        cwd=REPO_ROOT,
    )


def test_the_signing_script_signs_then_verifies_and_never_echoes_the_key(
    tmp_path: Path,
) -> None:
    """#453: the key-holding job's entry point, end to end."""

    root = make_root(tmp_path)
    dist = make_dist(tmp_path)
    manifest = dist / MANIFEST_NAME
    write_manifest(dist, manifest, root=root)
    signature = dist / SIGNATURE_NAME
    args = [
        "--dist", str(dist),
        "--manifest", str(manifest),
        "--sig", str(signature),
        "--expect-tag", "v0.2.0",
        "--sign",
    ]

    first = run_sign_script(args)
    assert first.returncode == 0, first.stderr
    assert KEY not in first.stdout + first.stderr
    assert signature.is_file()
    written = signature.read_bytes()
    assert run_sign_script(args).returncode == 0
    assert signature.read_bytes() == written, "a second sign over one manifest is byte-identical"

    verify = [arg for arg in args if arg != "--sign"]
    assert run_sign_script(verify).returncode == 0

    # A changed artifact is a verdict (1), not a crash and not a pass.
    (dist / "janus-0.2.0-py3-none-any.whl").write_bytes(b"PK\x03\x04tampered")
    verdict = run_sign_script(verify)
    assert verdict.returncode == 1
    assert "mismatch" in verdict.stderr

    # A missing key fails closed (2) and writes nothing.
    signature.unlink()
    failed = run_sign_script(args, key=None)
    assert failed.returncode == 2
    assert f"{KEY_ENV} is not set" in failed.stderr
    assert not signature.exists()


def test_the_stdlib_signer_imports_no_dependency_tree() -> None:
    """The sign job must not load third-party packages at all (#453 AC3)."""

    probe = (
        "import sys; sys.path.insert(0, 'core'); import janus.release_sign; "
        "print(sorted(name for name in ('pydantic', 'typer', 'pandas', 'numpy', 'httpx') "
        "if name in sys.modules))"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


@pytest.mark.parametrize("tag", ["", "v", " ", "vv0.4.0", "0.2.0\n", "v0.2.0\n"])
def test_verify_dist_refuses_a_malformed_expect_tag(tmp_path: Path, tag: str) -> None:
    _, dist, manifest, _, _ = signed(tmp_path)
    with pytest.raises(ReleaseError, match="--expect-tag"):
        verify_dist(dist, manifest, expect_tag=tag)
    assert verify_dist(dist, manifest, expect_tag=None)["ok"] is True
    assert verify_dist(dist, manifest, expect_tag="0.2.0")["ok"] is True
    assert verify_dist(dist, manifest, expect_tag="v0.2.0")["ok"] is True


@pytest.mark.parametrize("tag", ["", " ", "vv0.4.0", "v0.2.0\n"])
def test_cli_verify_refuses_a_malformed_expect_tag(
    tmp_path, monkeypatch, tag: str
) -> None:
    _, dist, manifest, _, _ = signed(tmp_path)
    monkeypatch.setenv(KEY_ENV, KEY)
    base = ["release", "verify", "--dist", str(dist), "--manifest", str(manifest)]
    plain = runner.invoke(app, [*base, "--expect-tag", tag])
    assert plain.exit_code == 2 and "--expect-tag" in plain.output
    checked = runner.invoke(app, [*base, "--expect-tag", tag, "--json"])
    assert checked.exit_code == 2, checked.output
    report = json.loads(checked.stdout)
    assert report["ok"] is False and report["input_errors"]
    assert any("--expect-tag" in error for error in report["errors"])


@pytest.mark.parametrize("tag", ["", "v", " ", "vv0.4.0", "v0.2.0\n"])
def test_sign_script_refuses_a_malformed_expect_tag(tmp_path: Path, tag: str) -> None:
    root = make_root(tmp_path)
    dist = make_dist(tmp_path)
    manifest = dist / MANIFEST_NAME
    write_manifest(dist, manifest, root=root)
    signature = dist / SIGNATURE_NAME
    args = ["--dist", str(dist), "--manifest", str(manifest), "--sig", str(signature)]
    omitted = run_sign_script([*args, "--sign"])
    assert omitted.returncode == 0, omitted.stderr
    assert run_sign_script(args).returncode == 0, "omitting --expect-tag still verifies"
    signature.unlink()
    refused = run_sign_script([*args, "--expect-tag", tag, "--sign"])
    assert refused.returncode == 2
    assert "--expect-tag" in refused.stderr
    assert not signature.exists()
