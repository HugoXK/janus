"""Tests for the release-notes generator (#988).

The notes are rendered from `dist/` and `CHANGELOG.md` by a stdlib-only
script, so the artifact digest table and the changelog section are deterministic
and testable without running the publish job. No network and no GitHub API.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import release_notes
from scripts.release import changelog_section_from_path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_notes.py"
TAG = "v0.3.0"
VERSION = "0.3.0"

CHANGELOG = """# Changelog

## [Unreleased]

## [0.3.0] - 2026-12-21

### Fixed

- release: the notes fold the Unreleased entries below this heading.

## [0.2.0] - 2026-11-30

- old release notes.
"""

SECTION_030 = "\n".join(
    [
        "## [0.3.0] - 2026-12-21",
        "",
        "### Fixed",
        "",
        "- release: the notes fold the Unreleased entries below this heading.",
    ]
)

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# The real v0.3.0 manifest lists these four artifacts (wheel and sdist under
# python/, SBOM and tgz at the root) and neither MANIFEST.json nor MANIFEST.sig.
_MANIFEST_ARTIFACTS = {
    "SBOM.json": b'{"spdxVersion": "SPDX-2.3"}\n',
    "hugoxk-janus-dsh-0.3.0.tgz": b"plugin tarball bytes",
    "python/janus_market-0.3.0-py3-none-any.whl": b"wheel bytes",
    "python/janus_market-0.3.0.tar.gz": b"sdist bytes",
}
_MANIFEST_PAYLOAD = {
    "manifest_version": 1,
    "sbom": {"path": "SBOM.json", "sha256": _sha256(_MANIFEST_ARTIFACTS["SBOM.json"])},
    "versions": {"npm": "0.3.0", "python": "0.3.0", "schema": "6", "tag": "v0.3.0"},
    "artifacts": [
        {"bytes": len(data), "path": path, "sha256": _sha256(data)}
        for path, data in sorted(_MANIFEST_ARTIFACTS.items())
    ],
}
ARTIFACTS = {
    "dist/MANIFEST.json": (json.dumps(_MANIFEST_PAYLOAD, indent=2, sort_keys=True) + "\n").encode(),
    "dist/MANIFEST.sig": b'{"algorithm": "hmac-sha256", "key_id": "default"}\n',
    **{f"dist/{path}": data for path, data in _MANIFEST_ARTIFACTS.items()},
}


def _tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    dist = tmp_path / "dist"
    (dist / "python").mkdir(parents=True)
    for relative, data in ARTIFACTS.items():
        (tmp_path / relative).write_bytes(data)
    # Dotfiles and directories are not release artifacts.
    (dist / ".DS_Store").write_bytes(b"mac metadata")
    (dist / ".keep").write_bytes(b"")
    (dist / "python" / ".staging").write_bytes(b"not an artifact")
    (dist / "nested").mkdir()
    (dist / "nested" / "ignored.whl").write_bytes(b"not directly under dist/")
    (dist / "python" / "nested").mkdir()
    (dist / "python" / "nested" / "ignored.whl").write_bytes(b"nested")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG, encoding="utf-8")
    out = tmp_path / "release-notes.md"
    return dist, changelog, out


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        text=True,
        capture_output=True,
        check=False,
    )


def _cli_args(dist: Path, changelog: Path, out: Path | None = None) -> tuple[str, ...]:
    args = ["--dist", str(dist), "--tag", TAG, "--changelog", str(changelog)]
    if out is not None:
        args.extend(["--out", str(out)])
    return tuple(args)


def test_release_notes_render_the_header_and_artifact_digest_table(tmp_path: Path) -> None:
    dist, changelog, _ = _tree(tmp_path)

    text = release_notes.render_release_notes(dist, TAG, changelog)

    assert text.startswith("## Janus v0.3.0\n")
    assert "Image: `ghcr.io/hugoxk/janus:v0.3.0` (`linux/amd64`, `linux/arm64`)." in text
    assert "| artifact | sha256 |" in text
    assert "| --- | --- |" in text
    for relative, data in ARTIFACTS.items():
        name = Path(relative).name
        assert f"| {name} | {_sha256(data)} |" in text


def test_rows_are_sorted_by_basename(tmp_path: Path) -> None:
    dist, changelog, _ = _tree(tmp_path)

    text = release_notes.render_release_notes(dist, TAG, changelog)

    rows = [
        line.split("|")[1].strip()
        for line in text.splitlines()
        if line.startswith("| ") and not line.startswith("| artifact ") and line != "| --- | --- |"
    ]
    names = sorted(Path(relative).name for relative in ARTIFACTS)
    assert rows == names


def test_dotfiles_and_directories_are_excluded(tmp_path: Path) -> None:
    dist, changelog, _ = _tree(tmp_path)

    text = release_notes.render_release_notes(dist, TAG, changelog)

    for excluded in (".DS_Store", ".keep", ".staging", "ignored.whl", "nested"):
        assert excluded not in text


def test_the_changelog_section_is_emitted_verbatim(tmp_path: Path) -> None:
    dist, changelog, _ = _tree(tmp_path)

    text = release_notes.render_release_notes(dist, TAG, changelog)

    assert SECTION_030 in text
    assert "## [Unreleased]" not in text
    assert "old release notes." not in text
    assert text.endswith(SECTION_030 + "\n")
    # The folded section follows a blank line after the digest table.
    assert "| --- | --- |\n" in text
    table_end = text.index("\n\n" + SECTION_030)
    assert table_end > text.index("| --- | --- |")


def test_two_runs_over_the_same_inputs_are_byte_identical(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)

    first = _run(*_cli_args(dist, changelog, out))
    first_bytes = out.read_bytes()
    second_out = tmp_path / "release-notes-2.md"
    second = _run(*_cli_args(dist, changelog, second_out))

    assert first.returncode == second.returncode == 0
    assert first.stdout == second.stdout == ""
    assert out.read_bytes() == second_out.read_bytes() == first_bytes
    assert release_notes.render_release_notes(dist, TAG, changelog) == first_bytes.decode("utf-8")


def test_cli_prints_to_stdout_when_out_is_omitted(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)

    result = _run(*_cli_args(dist, changelog))

    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout == release_notes.render_release_notes(dist, TAG, changelog)
    assert not out.exists()


def test_cli_writes_the_out_file(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)

    result = _run(*_cli_args(dist, changelog, out))

    assert result.returncode == 0
    assert result.stdout == "" and result.stderr == ""
    assert out.read_text(encoding="utf-8") == release_notes.render_release_notes(
        dist, TAG, changelog
    )


def test_missing_dist_dir_exits_2_and_writes_no_output(tmp_path: Path) -> None:
    _, changelog, out = _tree(tmp_path)
    missing = tmp_path / "no-such-dist"

    result = _run(*_cli_args(missing, changelog, out))

    assert result.returncode == 2
    assert "release notes failed" in result.stderr
    assert str(missing) in result.stderr
    assert not out.exists()


def test_missing_changelog_exits_2_and_writes_no_output(tmp_path: Path) -> None:
    dist, _, out = _tree(tmp_path)
    missing = tmp_path / "NO_CHANGELOG.md"

    result = _run(*_cli_args(dist, missing, out))

    assert result.returncode == 2
    assert "release notes failed" in result.stderr
    assert not out.exists()


def test_absent_version_section_exits_2_and_writes_no_output(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)
    changelog.write_text("# Changelog\n\n## [0.2.0] - 2026-11-30\n\n- old.\n", encoding="utf-8")

    result = _run(*_cli_args(dist, changelog, out))

    assert result.returncode == 2
    assert "has no ## [0.3.0] section" in result.stderr
    assert not out.exists()


@pytest.mark.parametrize(
    "changelog_text",
    [
        "# Changelog\n\n## [0.3.0]\n",
        "# Changelog\n\n## [0.3.0]\n\n  \n",
        "# Changelog\n\n## [0.3.0]\n\n## [0.2.0]\n\n- old.\n",
    ],
    ids=["heading-only", "whitespace-only", "next-heading"],
)
def test_empty_version_section_exits_2_and_writes_no_output(
    tmp_path: Path, changelog_text: str
) -> None:
    dist, changelog, out = _tree(tmp_path)
    changelog.write_text(changelog_text, encoding="utf-8")

    result = _run(*_cli_args(dist, changelog, out))

    assert result.returncode == 2
    assert "empty ## [0.3.0] section" in result.stderr
    assert not out.exists()


def test_invalid_tag_exits_2_and_writes_no_output(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)

    result = _run("--dist", str(dist), "--tag", "not-a-tag", "--changelog", str(changelog),
                  "--out", str(out))

    assert result.returncode == 2
    assert "release notes failed" in result.stderr
    assert not out.exists()


def test_dist_that_is_a_file_exits_2(tmp_path: Path) -> None:
    _, changelog, out = _tree(tmp_path)
    not_a_dir = tmp_path / "dist-file"
    not_a_dir.write_bytes(b"x")

    result = _run(*_cli_args(not_a_dir, changelog, out))

    assert result.returncode == 2
    assert "not a directory" in result.stderr
    assert not out.exists()


def _temp_files(directory: Path) -> list[Path]:
    return [path for path in directory.iterdir() if path.name.startswith(".") and path.name.endswith(".tmp")]


def test_symlinks_to_files_and_directories_are_excluded(tmp_path: Path) -> None:
    dist, changelog, _ = _tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "outside-secret.txt"
    outside_file.write_bytes(b"bytes outside dist/")
    (dist / "link-to-file.txt").symlink_to(outside_file)
    (dist / "link-to-dir").symlink_to(outside)
    (dist / "python" / "link-to-file.txt").symlink_to(outside_file)
    (dist / "python" / "link-to-dir").symlink_to(outside)

    paths = release_notes.artifact_paths(dist)
    text = release_notes.render_release_notes(dist, TAG, changelog)

    assert [path.name for path in paths] == sorted(Path(relative).name for relative in ARTIFACTS)
    for excluded in ("link-to-file.txt", "link-to-dir"):
        assert excluded not in text
    assert _sha256(outside_file.read_bytes()) not in text


def test_a_symlinked_python_subdirectory_is_not_traversed(tmp_path: Path) -> None:
    dist, changelog, _ = _tree(tmp_path)
    shutil.rmtree(dist / "python")
    outside = tmp_path / "outside-python"
    outside.mkdir()
    (outside / "janus_market-9.9.9-py3-none-any.whl").write_bytes(b"outside wheel")
    (dist / "python").symlink_to(outside, target_is_directory=True)

    text = release_notes.render_release_notes(dist, TAG, changelog)

    assert "janus_market-9.9.9-py3-none-any.whl" not in text
    assert _sha256(b"outside wheel") not in text


def test_invalid_tag_preserves_a_pre_existing_output_file(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)
    out.write_bytes(b"pre-existing notes\n")

    result = _run("--dist", str(dist), "--tag", "not-a-tag", "--changelog", str(changelog),
                  "--out", str(out))

    assert result.returncode == 2
    assert out.read_bytes() == b"pre-existing notes\n"
    assert _temp_files(tmp_path) == []


def test_valid_out_write_leaves_no_temp_file(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)

    result = _run(*_cli_args(dist, changelog, out))

    assert result.returncode == 0
    assert out.read_text(encoding="utf-8") == release_notes.render_release_notes(
        dist, TAG, changelog
    )
    assert _temp_files(tmp_path) == []


def test_out_path_that_is_a_directory_exits_2(tmp_path: Path) -> None:
    dist, changelog, _ = _tree(tmp_path)
    out_dir = tmp_path / "out-dir"
    out_dir.mkdir()

    result = _run(*_cli_args(dist, changelog, out_dir))

    assert result.returncode == 2
    assert "release notes failed" in result.stderr
    assert "not a regular file" in result.stderr
    assert out_dir.is_dir()


def test_write_error_preserves_existing_output_and_cleans_up_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dist, changelog, out = _tree(tmp_path)
    out.write_bytes(b"pre-existing notes\n")

    def fail_write(*args: object, **kwargs: object) -> None:
        raise OSError("simulated write failure")

    monkeypatch.setattr(release_notes.Path, "write_text", fail_write)
    rc = release_notes.main(list(_cli_args(dist, changelog, out)))

    assert rc == 2
    assert out.read_bytes() == b"pre-existing notes\n"
    assert _temp_files(tmp_path) == []
    assert "simulated write failure" in capsys.readouterr().err


def test_replace_error_preserves_existing_output_and_cleans_up_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dist, changelog, out = _tree(tmp_path)
    out.write_bytes(b"pre-existing notes\n")

    def fail_replace(src: object, dst: object) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(release_notes.os, "replace", fail_replace)
    rc = release_notes.main(list(_cli_args(dist, changelog, out)))

    assert rc == 2
    assert out.read_bytes() == b"pre-existing notes\n"
    assert _temp_files(tmp_path) == []
    assert "simulated replace failure" in capsys.readouterr().err


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod 000 is only unreadable for a non-root POSIX user",
)
def test_unreadable_changelog_exits_2_with_a_clear_error(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)
    changelog.chmod(0o000)
    try:
        result = _run(*_cli_args(dist, changelog, out))
    finally:
        changelog.chmod(0o644)

    assert result.returncode == 2
    assert "release notes failed" in result.stderr
    assert "could not read" in result.stderr
    assert str(changelog) in result.stderr
    assert "Permission denied" in result.stderr or "PermissionError" in result.stderr
    assert not out.exists()


def test_the_image_name_matches_the_release_workflow_env() -> None:
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    env_block = workflow.split("\nenv:\n", 1)[1].split("\njobs:\n", 1)[0]
    images = [
        line.split(":", 1)[1].strip()
        for line in env_block.splitlines()
        if line.strip().startswith("IMAGE:")
    ]

    assert images == [release_notes.IMAGE]


OLD_INLINE_BASH = r"""set -euo pipefail
{
  echo "## Janus ${GITHUB_REF_NAME}"
  echo
  echo "Image: \`${IMAGE}:${GITHUB_REF_NAME}\` (\`linux/amd64\`, \`linux/arm64\`)."
  echo
  echo "| artifact | sha256 |"
  echo "| --- | --- |"
  for artifact in dist/* dist/python/*; do
    [ -f "$artifact" ] || continue
    printf '| %s | %s |\n' "$(basename "$artifact")" \
      "$(sha256sum "$artifact" | cut -d' ' -f1)"
  done
  echo
  python3 scripts/release.py --root . --changelog-section "${GITHUB_REF_NAME#v}"
} > release-notes.md
"""


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("sha256sum") is None,
    reason="needs bash and coreutils sha256sum",
)
def test_old_inline_bash_and_the_script_are_byte_identical(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    shutil.copytree(dist, legacy / "dist")
    shutil.copy2(changelog, legacy / "CHANGELOG.md")
    (legacy / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "release.py", legacy / "scripts" / "release.py")
    legacy_script = legacy / "old-notes.sh"
    legacy_script.write_text(OLD_INLINE_BASH, encoding="utf-8")

    env = {
        **os.environ,
        "GITHUB_REF_NAME": TAG,
        "IMAGE": release_notes.IMAGE,
        "LC_ALL": "C",
    }
    legacy_run = subprocess.run(
        ["bash", str(legacy_script)],
        cwd=legacy,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    script_run = _run(*_cli_args(dist, changelog, out))

    assert legacy_run.returncode == 0, legacy_run.stderr
    assert script_run.returncode == 0, script_run.stderr
    assert out.read_bytes() == (legacy / "release-notes.md").read_bytes()


def test_release_notes_imports_the_release_changelog_parser() -> None:
    assert release_notes.changelog_section_from_path is changelog_section_from_path


def test_the_script_is_stdlib_only_and_offline() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {
        "__future__",
        "argparse",
        "hashlib",
        "json",
        "os",
        "pathlib",
        "re",
        "release",
        "scripts",
        "sys",
        "tempfile",
        "verify_release_upload",
    }
    assert "urllib" not in imported and "http" not in imported and "socket" not in imported


def test_publish_github_calls_the_notes_script() -> None:
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    github = workflow[workflow.index("\n  publish-github:\n") :]
    assert (
        'python3 scripts/release_notes.py --dist dist --tag "${GITHUB_REF_NAME}" '
        "--changelog CHANGELOG.md --out release-notes.md"
    ) in github
    assert "sha256sum" not in github
    assert "body_path: release-notes.md" in github


def _flat_assets(tmp_path: Path) -> Path:
    assets = tmp_path / "downloaded-assets"
    assets.mkdir()
    for relative, data in ARTIFACTS.items():
        (assets / Path(relative).name).write_bytes(data)
    return assets


def _asset_run(
    assets: Path, changelog: Path, out: Path, *, tag: str = TAG
) -> subprocess.CompletedProcess[str]:
    return _run(
        "--assets-dir", str(assets), "--tag", tag, "--changelog", str(changelog), "--out", str(out)
    )


def test_valid_assets_dir_is_byte_identical_to_dist_on_v0_3_0_assets(tmp_path: Path) -> None:
    dist, changelog, dist_out = _tree(tmp_path)
    assets = _flat_assets(tmp_path)
    payload = json.loads((assets / "MANIFEST.json").read_text(encoding="utf-8"))
    assert {entry["path"] for entry in payload["artifacts"]} == set(_MANIFEST_ARTIFACTS)
    first, second = tmp_path / "notes-1.md", tmp_path / "notes-2.md"
    assert _run(*_cli_args(dist, changelog, dist_out)).returncode == 0
    for out in (first, second):
        result = _asset_run(assets, changelog, out)
        assert result.returncode == 0, result.stderr
        assert result.stdout == result.stderr == ""
    assert dist_out.read_bytes() == first.read_bytes() == second.read_bytes()


def test_assets_dir_rejects_missing_extra_and_wrong_version(tmp_path: Path) -> None:
    _, changelog, out = _tree(tmp_path)
    source = _flat_assets(tmp_path)
    old, new = "janus_market-0.3.0-py3-none-any.whl", "janus_market-0.2.0-py3-none-any.whl"
    cases = [
        ("missing", lambda a: (a / "MANIFEST.sig").unlink(), ["missing assets: MANIFEST.sig"]),
        ("extra", lambda a: (a / "unexpected.txt").write_bytes(b"x"), ["unexpected assets: unexpected.txt"]),
        ("wrong-version", lambda a: (a / old).rename(a / new), [f"unexpected assets: {new}", f"missing assets: {old}"]),
    ]
    for name, mutate, expected in cases:
        case = tmp_path / name
        case.mkdir()
        assets = case / "assets"
        shutil.copytree(source, assets)
        mutate(assets)
        result = _asset_run(assets, changelog, out)
        assert result.returncode == 2, name
        assert "release notes failed" in result.stderr
        for text in expected:
            assert text in result.stderr
        assert not out.exists()


def test_assets_dir_rejects_a_symlink_asset(tmp_path: Path) -> None:
    assets = _flat_assets(tmp_path)
    _, changelog, out = _tree(tmp_path)
    outside = tmp_path / "outside-sbom.json"
    outside.write_bytes(b"outside bytes")
    (assets / "SBOM.json").unlink()
    (assets / "SBOM.json").symlink_to(outside)
    result = _asset_run(assets, changelog, out)
    assert result.returncode == 2
    assert "symlink" in result.stderr and "SBOM.json" in result.stderr
    assert not out.exists()


def test_missing_assets_dir_exits_2(tmp_path: Path) -> None:
    _, changelog, out = _tree(tmp_path)
    missing = tmp_path / "no-such-assets"
    result = _asset_run(missing, changelog, out)
    assert result.returncode == 2
    assert "does not exist" in result.stderr and str(missing) in result.stderr
    assert not out.exists()


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod 000 is only unreadable for a non-root POSIX user",
)
def test_unreadable_assets_dir_exits_2(tmp_path: Path) -> None:
    assets = _flat_assets(tmp_path)
    _, changelog, out = _tree(tmp_path)
    assets.chmod(0o000)
    try:
        result = _asset_run(assets, changelog, out)
    finally:
        assets.chmod(0o755)
    assert result.returncode == 2
    assert "could not read assets directory" in result.stderr
    assert not out.exists()


def test_assets_dir_rejects_invalid_tag_and_dist_together(tmp_path: Path) -> None:
    dist, changelog, out = _tree(tmp_path)
    assets = _flat_assets(tmp_path)
    invalid = _asset_run(assets, changelog, out, tag="not-a-tag")
    together = _run("--dist", str(dist), "--assets-dir", str(assets), "--tag", TAG,
                    "--changelog", str(changelog), "--out", str(out))
    assert invalid.returncode == together.returncode == 2
    assert "release notes failed" in invalid.stderr
    assert "not allowed with argument" in together.stderr
    assert not out.exists()

@pytest.mark.parametrize(
    ("asset", "mutation", "error"),
    [
        ("janus_market-0.3.0-py3-none-any.whl", "truncate", "bytes mismatch"),
        ("janus_market-0.3.0-py3-none-any.whl", "swap", "sha256 mismatch"),
        ("janus_market-0.3.0.tar.gz", "append", "bytes mismatch"),
    ],
)
def test_assets_dir_verifies_downloaded_bytes(tmp_path: Path, asset: str, mutation: str, error: str) -> None:
    _, changelog, out = _tree(tmp_path)
    assets = _flat_assets(tmp_path)
    path, data = assets / asset, (assets / asset).read_bytes()
    path.write_bytes(
        data[: len(data) // 2] if mutation == "truncate"
        else bytes([data[0] ^ 1]) + data[1:] if mutation == "swap"
        else data + b"extra"
    )
    result = _asset_run(assets, changelog, out)
    assert result.returncode == 2
    assert "release notes failed" in result.stderr and error in result.stderr
    assert asset in result.stderr and not out.exists()


@pytest.mark.parametrize(
    ("kind", "expected", "named"),
    [
        ("bad-json", "invalid manifest", "MANIFEST.json"),
        ("bad-digest", "invalid sha256 digest", "SBOM.json"),
        ("uppercase-digest", "invalid sha256 digest", "SBOM.json"),
        ("unsafe-path", "invalid artifact path", "../../etc/passwd"),
        ("names-manifest", "self-verified", "MANIFEST.json"),
        ("names-signature", "self-verified", "MANIFEST.sig"),
        ("omits-asset", "missing artifact", "SBOM.json"),
    ],
)
def test_assets_dir_rejects_a_malformed_manifest(tmp_path: Path, kind: str, expected: str, named: str) -> None:
    _, changelog, out = _tree(tmp_path)
    assets = _flat_assets(tmp_path)
    manifest = assets / "MANIFEST.json"
    if kind == "bad-json":
        manifest.write_bytes(b"{not json")
    else:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        entry = payload["artifacts"][0]
        if kind == "bad-digest":
            entry["sha256"] = "z" * 64
        elif kind == "uppercase-digest":
            entry["sha256"] = entry["sha256"].upper()
        elif kind == "unsafe-path":
            entry["path"] = "../../etc/passwd"
        elif kind.startswith("names-"):
            name = "MANIFEST.sig" if kind == "names-signature" else "MANIFEST.json"
            payload["artifacts"].append({"path": name, "sha256": _sha256(b"x"), "bytes": 1})
        elif kind == "omits-asset":
            payload["artifacts"].remove(entry)
        manifest.write_text(json.dumps(payload), encoding="utf-8")
    result = _asset_run(assets, changelog, out)
    assert result.returncode == 2
    assert "release notes failed" in result.stderr
    assert expected in result.stderr and named in result.stderr and not out.exists()


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("missing-version", "manifest_version"),
        ("unsupported-version", "manifest_version"),
        ("missing-sbom", "sbom"),
        ("bad-sbom-path", "sbom.path"),
        ("bad-sbom-digest", "sbom.sha256"),
        ("missing-versions", "versions"),
        ("bad-tag", "versions.tag"),
    ],
)
def test_assets_dir_rejects_malformed_manifest_top_level(
    tmp_path: Path, kind: str, expected: str
) -> None:
    _, changelog, out = _tree(tmp_path)
    assets = _flat_assets(tmp_path)
    manifest = assets / "MANIFEST.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    if kind == "missing-version":
        payload.pop("manifest_version")
    elif kind == "unsupported-version":
        payload["manifest_version"] = 2
    elif kind == "missing-sbom":
        payload.pop("sbom")
    elif kind == "bad-sbom-path":
        payload["sbom"]["path"] = "OTHER.json"
    elif kind == "bad-sbom-digest":
        payload["sbom"]["sha256"] = "z" * 64
    elif kind == "missing-versions":
        payload.pop("versions")
    elif kind == "bad-tag":
        payload["versions"]["tag"] = "0.3.0"
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    result = _asset_run(assets, changelog, out)

    assert result.returncode == 2
    assert "release notes failed" in result.stderr
    assert expected in result.stderr and "MANIFEST.json" in result.stderr
    assert not out.exists()


def test_assets_dir_refuses_a_manifest_tag_that_disagrees_with_the_cli_tag(
    tmp_path: Path,
) -> None:
    _, changelog, out = _tree(tmp_path)
    assets = _flat_assets(tmp_path)
    manifest = assets / "MANIFEST.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["versions"]["tag"] = "v0.2.0"
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    result = _asset_run(assets, changelog, out)

    assert result.returncode == 2
    assert "versions.tag" in result.stderr
    assert "does not match --tag" in result.stderr
    assert "v0.2.0" in result.stderr and TAG in result.stderr
    assert not out.exists()


def test_assets_dir_refuses_an_sbom_top_level_digest_mismatch(tmp_path: Path) -> None:
    _, changelog, out = _tree(tmp_path)
    assets = _flat_assets(tmp_path)
    manifest = assets / "MANIFEST.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["sbom"]["sha256"] = _sha256(b"different sbom bytes")
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    result = _asset_run(assets, changelog, out)

    assert result.returncode == 2
    assert "sbom mismatch" in result.stderr and "SBOM.json" in result.stderr
    assert not out.exists()


def test_assets_dir_wraps_invalid_tag_in_release_notes_error(tmp_path: Path) -> None:
    assets = _flat_assets(tmp_path)
    with pytest.raises(release_notes.ReleaseNotesError):
        release_notes.assets_dir_entries(assets, "not-a-tag")
