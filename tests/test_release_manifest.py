from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.release import (
    MANIFEST_NAME,
    ReleaseError,
    build_manifest,
    verify_dist,
    write_manifest,
)

runner = CliRunner()


def make_root(tmp_path: Path, version: str = "0.2.0") -> Path:
    """A minimal release root: the four version holders plus a core package."""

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


def build(tmp_path: Path, **kwargs):
    root = make_root(tmp_path)
    dist = make_dist(tmp_path)
    return root, dist


def test_manifest_is_deterministic_sorted_and_clock_free(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    first = build_manifest(dist, root=root)
    second = build_manifest(dist, root=root)
    assert first == second

    paths = [entry["path"] for entry in first["artifacts"]]
    assert paths == sorted(paths)
    assert "SBOM.json" in paths
    assert MANIFEST_NAME not in paths

    assert first["versions"]["python"] == "0.2.0"
    assert first["versions"]["npm"] == "0.2.0"
    assert first["versions"]["tag"] == "v0.2.0"
    assert isinstance(first["versions"]["schema"], str) and first["versions"]["schema"]
    assert first["sbom"]["path"] == "SBOM.json"
    assert len(first["sbom"]["sha256"]) == 64
    assert "timestamp" not in json.dumps(first)
    for entry in first["artifacts"]:
        assert len(entry["sha256"]) == 64
        assert entry["bytes"] >= 0


def test_manifest_written_twice_is_byte_identical(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    first = out.read_bytes()
    write_manifest(dist, out, root=root)
    assert out.read_bytes() == first


def test_manifest_without_sbom_fails_closed(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    (dist / "SBOM.json").unlink()
    out = dist / MANIFEST_NAME
    with pytest.raises(ReleaseError) as excinfo:
        write_manifest(dist, out, root=root)
    assert "SBOM.json" in str(excinfo.value)
    assert not out.exists()


def test_manifest_of_empty_dist_fails_closed(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    for path in dist.iterdir():
        path.unlink()
    with pytest.raises(ReleaseError):
        build_manifest(dist, root=root)


def test_manifest_version_mismatch_fails_closed(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    package = root / "dsh-plugin" / "package.json"
    package.write_text(json.dumps({"name": "janus-plugin", "version": "9.9.9"}), encoding="utf-8")
    with pytest.raises(ReleaseError) as excinfo:
        build_manifest(dist, root=root)
    assert "version" in str(excinfo.value)


def test_verify_accepts_a_clean_dist(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    report = verify_dist(dist, out)
    assert report["ok"] is True
    assert report["errors"] == []
    assert len(report["artifacts"]) == 3


def test_verify_rejects_one_changed_byte(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    wheel = dist / "janus-0.2.0-py3-none-any.whl"
    wheel.write_bytes(wheel.read_bytes() + b"x")
    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any("janus-0.2.0-py3-none-any.whl" in error for error in report["errors"])
    assert any("mismatch" in error for error in report["errors"])


def test_verify_reports_missing_and_undeclared(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    (dist / "janus-0.2.0.tar.gz").unlink()
    (dist / "janus-0.2.0-extra.whl").write_bytes(b"late arrival")
    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert "missing: janus-0.2.0.tar.gz" in report["errors"]
    assert "undeclared: janus-0.2.0-extra.whl" in report["errors"]


def test_verify_reports_sbom_mismatch(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    (dist / "SBOM.json").write_text('{"bomFormat": "CycloneDX"}\n', encoding="utf-8")
    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any(error.startswith("sbom mismatch") for error in report["errors"])


def test_verify_reports_tag_mismatch(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    assert verify_dist(dist, out, expect_tag="v0.2.0")["ok"] is True
    report = verify_dist(dist, out, expect_tag="v0.3.0")
    assert report["ok"] is False
    assert any(error.startswith("tag mismatch") for error in report["errors"])


def test_cli_manifest_and_verify_exit_codes(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    made = runner.invoke(
        app, ["release", "manifest", "--dist", str(dist), "--out", str(out), "--root", str(root)]
    )
    assert made.exit_code == 0, made.output
    assert out.exists()

    checked = runner.invoke(
        app, ["release", "verify", "--dist", str(dist), "--manifest", str(out), "--json"]
    )
    assert checked.exit_code == 0, checked.output
    assert json.loads(checked.stdout)["ok"] is True

    (dist / "janus-0.2.0-py3-none-any.whl").write_bytes(b"tampered")
    failed = runner.invoke(
        app, ["release", "verify", "--dist", str(dist), "--manifest", str(out), "--json"]
    )
    assert failed.exit_code == 1, failed.output
    assert json.loads(failed.stdout)["ok"] is False


def test_cli_rejects_bad_inputs_with_exit_two(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    missing = runner.invoke(
        app,
        ["release", "verify", "--dist", str(dist), "--manifest", str(out)],
    )
    assert missing.exit_code == 2, missing.output

    empty = tmp_path / "empty-dist"
    empty.mkdir()
    (empty / "SBOM.json").write_text("{}\n", encoding="utf-8")
    blank = runner.invoke(
        app,
        [
            "release",
            "manifest",
            "--dist",
            str(empty),
            "--out",
            str(empty / MANIFEST_NAME),
            "--root",
            str(root),
        ],
    )
    assert blank.exit_code == 2, blank.output
