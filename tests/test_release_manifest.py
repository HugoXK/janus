from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.release import (
    MANIFEST_NAME,
    ReleaseError,
    _safe_target,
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


def _manifest_payload(dist: Path, out: Path) -> dict:
    return json.loads(out.read_text(encoding="utf-8"))


def test_manifest_rejects_non_semver_version(tmp_path: Path) -> None:
    root = make_root(tmp_path, version="not-semver")
    dist = make_dist(tmp_path)
    with pytest.raises(ReleaseError) as excinfo:
        build_manifest(dist, root=root)
    assert "semantic version" in str(excinfo.value)


def test_verify_rejects_unsupported_manifest_version(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    payload = _manifest_payload(dist, out)

    payload["manifest_version"] = 7
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    with pytest.raises(ReleaseError) as excinfo:
        verify_dist(dist, out)
    assert "manifest_version" in str(excinfo.value)

    payload.pop("manifest_version")
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    with pytest.raises(ReleaseError):
        verify_dist(dist, out)


def test_verify_rejects_sbom_path_that_is_not_the_sbom(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    payload = _manifest_payload(dist, out)
    payload["sbom"]["path"] = "../elsewhere/SBOM-v2.json"
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    with pytest.raises(ReleaseError) as excinfo:
        verify_dist(dist, out)
    assert "sbom" in str(excinfo.value)


@pytest.mark.parametrize("escape", ["../host-secret.txt", "/etc/hostname"])
def test_verify_refuses_artifact_paths_outside_dist(tmp_path: Path, escape: str) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    host = tmp_path / "host-secret.txt"
    host.write_bytes(b"a host file the verifier must not read")
    payload = _manifest_payload(dist, out)
    payload["artifacts"].append(
        {"path": escape, "sha256": "0" * 64, "bytes": host.stat().st_size}
    )
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    (dist / "janus-0.2.0-py3-none-any.whl").write_bytes(b"tampered")

    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any(error.startswith("unsafe path:") for error in report["errors"])
    assert report["input_errors"], "an unsafe manifest path is bad input, not a verdict"
    # One bad entry must not hide the remaining checks.
    assert any("mismatch" in error for error in report["errors"])
    # The escaping entry is never read, so its real digest cannot leak.
    host_digest = __import__("hashlib").sha256(host.read_bytes()).hexdigest()
    assert host_digest not in json.dumps(report)


def test_verify_reports_unreadable_file_as_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ``verify_dist`` lives in the stdlib-only signer module so the key-holding
    # job can import it without the dependency tree (#453); patch it there.
    import janus.release_sign as release

    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    real = release._file_digest

    def deny(path: Path):
        if path.name.endswith(".whl"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(release, "_file_digest", deny)
    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any(error.startswith("unreadable:") for error in report["errors"])

    checked = runner.invoke(
        app, ["release", "verify", "--dist", str(dist), "--manifest", str(out)]
    )
    assert checked.exit_code == 1, checked.output
    assert "unreadable:" in checked.output


def test_verify_reports_nested_manifest_added_after_the_build(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    (dist / "nested").mkdir()
    (dist / "nested" / MANIFEST_NAME).write_text("{}\n", encoding="utf-8")
    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert f"undeclared: nested/{MANIFEST_NAME}" in report["errors"]


def test_manifest_skips_dotfiles_and_verify_ignores_them(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    (dist / ".gitignore").write_text("*\n", encoding="utf-8")
    payload = build_manifest(dist, root=root)
    paths = [entry["path"] for entry in payload["artifacts"]]
    assert ".gitignore" not in paths

    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    assert verify_dist(dist, out)["ok"] is True
    (dist / ".gitignore").write_text("*\n# late edit\n", encoding="utf-8")
    assert verify_dist(dist, out)["ok"] is True


def test_dump_manifest_sorts_keys_regardless_of_insertion_order() -> None:
    from janus.release import dump_manifest

    payload = {"versions": {"tag": "v0.1.0", "python": "0.1.0"}, "artifacts": [], "sbom": {}}
    first = dump_manifest(payload)
    reordered = {"sbom": {}, "artifacts": [], "versions": {"python": "0.1.0", "tag": "v0.1.0"}}
    assert dump_manifest(reordered) == first
    assert first.index(b'"artifacts"') < first.index(b'"sbom"')


def test_manifest_skips_symlinked_files(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    outside = tmp_path / "outside.whl"
    outside.write_bytes(b"smuggled")
    (dist / "janus-0.2.0-py3-none-any.link.whl").symlink_to(outside)
    payload = build_manifest(dist, root=root)
    assert all("link.whl" not in entry["path"] for entry in payload["artifacts"])


def test_verify_reports_a_missing_sbom_once(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    (dist / "SBOM.json").unlink()
    report = verify_dist(dist, out)
    sbom_lines = [error for error in report["errors"] if "SBOM.json" in error]
    assert len(sbom_lines) == 1, report["errors"]


def test_module_form_runs_without_the_console_script() -> None:
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, "-m", "janus", "release", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "manifest" in done.stdout


def test_cli_verify_exits_two_on_an_unsafe_manifest_path(tmp_path: Path) -> None:
    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    payload = _manifest_payload(dist, out)
    payload["artifacts"].append({"path": "../host-secret.txt", "sha256": "0" * 64, "bytes": 1})
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    checked = runner.invoke(
        app, ["release", "verify", "--dist", str(dist), "--manifest", str(out)]
    )
    assert checked.exit_code == 2, checked.output
    assert "unsafe path:" in checked.output


def test_verify_refuses_artifact_reached_through_a_symlinked_directory(
    tmp_path: Path,
) -> None:
    """A path inside ``dist`` is not enough: a symlinked parent may point out.

    ``linkdir`` is a real directory entry in ``dist/``, so the static checks
    (absolute, ``..``) pass; only resolving the parent exposes the escape.
    """

    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    outside = tmp_path / "outside"
    outside.mkdir()
    host = outside / "host-secret.txt"
    host.write_bytes(b"a host file the verifier must not read")
    (dist / "linkdir").symlink_to(outside, target_is_directory=True)
    payload = _manifest_payload(dist, out)
    payload["artifacts"].append(
        {"path": "linkdir/host-secret.txt", "sha256": "0" * 64, "bytes": host.stat().st_size}
    )
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any(error.startswith("unsafe path:") for error in report["errors"])
    assert report["input_errors"], "a symlinked escape is bad input, not a verdict"
    assert "linkdir/host-secret.txt" in json.dumps(report)
    assert hashlib.sha256(host.read_bytes()).hexdigest() not in json.dumps(report)


def test_verify_reports_symlink_loop_as_an_input_error(tmp_path: Path) -> None:
    """A self-referential link is bad input on every supported Python.

    ``pathlib`` does not make the loop an error everywhere: on 3.11/3.12
    ``resolve()`` raises ``RuntimeError``, on 3.13+ it can instead return a path
    that still contains the loop, so the verifier cannot rely on the exception
    alone. However that surfaces, the entry is ``unsafe path:`` and exit ``2``,
    never a traceback and never a plain ``missing:``.
    """

    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    (dist / "loop").symlink_to("loop")
    payload = _manifest_payload(dist, out)
    payload["artifacts"].append({"path": "loop", "sha256": "0" * 64, "bytes": 0})
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any(error.startswith("unsafe path:") for error in report["errors"])
    assert report["input_errors"]
    assert not any(error.startswith("missing: loop") for error in report["errors"])

    checked = runner.invoke(
        app, ["release", "verify", "--dist", str(dist), "--manifest", str(out), "--json"]
    )
    assert checked.exit_code == 2, checked.output
    assert "Traceback" not in checked.output
    assert "symlink loop" not in checked.output.lower()
    assert json.loads(checked.stdout)["ok"] is False


def test_verify_reports_a_two_hop_cycle_as_an_input_error(tmp_path: Path) -> None:
    """A cycle through two links is the same bad input as a direct self-loop.

    ``a -> b`` and ``b -> a`` never reach a file either; a resolver that only
    catches the single-link case (or only some Python versions) would report the
    entry as merely ``missing:`` and exit ``1``.
    """

    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    (dist / "ping").symlink_to("pong")
    (dist / "pong").symlink_to("ping")
    payload = _manifest_payload(dist, out)
    payload["artifacts"].append({"path": "ping", "sha256": "0" * 64, "bytes": 0})
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    assert _safe_target(dist, "ping") is None
    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any(error.startswith("unsafe path:") for error in report["errors"])
    assert report["input_errors"]

    checked = runner.invoke(
        app, ["release", "verify", "--dist", str(dist), "--manifest", str(out), "--json"]
    )
    assert checked.exit_code == 2, checked.output
    assert "Traceback" not in checked.output


def test_verify_reports_a_cycle_behind_a_symlinked_directory(tmp_path: Path) -> None:
    """The link is not the last component: the loop sits behind a symlinked dir.

    ``linkdir`` points outside ``dist/`` and the cycle lives in its target, so
    the escape check and the loop check both have to hold; neither may raise.
    """

    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "loop").symlink_to("loop")
    (dist / "linkdir").symlink_to(outside, target_is_directory=True)
    payload = _manifest_payload(dist, out)
    payload["artifacts"].append({"path": "linkdir/loop", "sha256": "0" * 64, "bytes": 0})
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    assert _safe_target(dist, "linkdir/loop") is None
    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any(error.startswith("unsafe path:") for error in report["errors"])
    assert report["input_errors"]

    checked = runner.invoke(
        app, ["release", "verify", "--dist", str(dist), "--manifest", str(out), "--json"]
    )
    assert checked.exit_code == 2, checked.output
    assert "Traceback" not in checked.output


def test_verify_keeps_a_symlink_to_an_inside_file_as_missing(tmp_path: Path) -> None:
    """AC3: a link that reaches a file inside ``dist/`` is still ``missing:``.

    ``release_files`` skips symlinks, so such an entry was never in a manifest a
    build wrote. Verification keeps reporting it as a verdict (exit ``1``, no
    ``input_errors``) and ``_safe_target`` returns the unresolved path.
    """

    root, dist = build(tmp_path)
    out = dist / MANIFEST_NAME
    write_manifest(dist, out, root=root)
    (dist / "alias.whl").symlink_to("janus-0.2.0-py3-none-any.whl")
    payload = _manifest_payload(dist, out)
    payload["artifacts"].append({"path": "alias.whl", "sha256": "0" * 64, "bytes": 0})
    out.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    target = _safe_target(dist, "alias.whl")
    assert target == dist / "alias.whl"
    assert target is not None and target.is_symlink()

    report = verify_dist(dist, out)
    assert report["ok"] is False
    assert any(error.startswith("missing: alias.whl") for error in report["errors"])
    assert report["input_errors"] == []

    checked = runner.invoke(
        app, ["release", "verify", "--dist", str(dist), "--manifest", str(out), "--json"]
    )
    assert checked.exit_code == 1, checked.output
    assert json.loads(checked.stdout)["ok"] is False


def test_dump_manifest_rejects_non_finite_numbers() -> None:
    """``allow_nan=False`` is the point: NaN/Infinity are not valid JSON."""

    from janus.release import dump_manifest

    with pytest.raises(ValueError):
        dump_manifest({"artifacts": [], "sbom": {}, "versions": {"x": float("nan")}})
    with pytest.raises(ValueError):
        dump_manifest({"artifacts": [], "sbom": {}, "versions": {"x": float("inf")}})
