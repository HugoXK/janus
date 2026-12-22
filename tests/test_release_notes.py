"""Tests for the release-notes generator (#988).

The notes are rendered from `dist/` and `CHANGELOG.md` by a stdlib-only
script, so the artifact digest table and the changelog section are deterministic
and testable without running the publish job. No network and no GitHub API.
"""

from __future__ import annotations

import ast
import hashlib
import subprocess
import sys
from pathlib import Path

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

ARTIFACTS = {
    "dist/MANIFEST.json": b'{"version": "0.3.0"}\n',
    "dist/MANIFEST.sig": b'{"digest": "deadbeef"}\n',
    "dist/SBOM.json": b'{"spdxVersion": "SPDX-2.3"}\n',
    "dist/hugoxk-janus-dsh-0.3.0.tgz": b"plugin tarball bytes",
    "dist/python/janus_market-0.3.0-py3-none-any.whl": b"wheel bytes",
    "dist/python/janus_market-0.3.0.tar.gz": b"sdist bytes",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
    assert imported <= {"__future__", "argparse", "hashlib", "re", "scripts", "release", "pathlib", "sys"}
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
