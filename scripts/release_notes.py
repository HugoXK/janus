#!/usr/bin/env python3
"""Render the GitHub release notes from dist/ and CHANGELOG.md.

The notes are the tag's artifact digest table followed by the folded
`## [<version>]` changelog section. Rendering is stdlib-only and offline: the
same inputs always produce the same bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

try:  # imported as `scripts.release_notes` (tests, repo root on sys.path)
    from scripts.release import SEMVER, changelog_section_from_path
    from scripts.check_release_assets import expected_assets
    from scripts.verify_release_upload import (
        MANIFEST_NAME,
        SBOM_NAME,
        SELF_VERIFIED,
        _manifest_entries,
    )
except ImportError:  # executed as `python3 scripts/release_notes.py`
    from release import SEMVER, changelog_section_from_path

    expected_assets = __import__("check_release_assets").expected_assets
    from verify_release_upload import (
        MANIFEST_NAME,
        SBOM_NAME,
        SELF_VERIFIED,
        _manifest_entries,
    )

IMAGE = "ghcr.io/hugoxk/janus"
CHUNK = 1024 * 1024
_PYTHON_ARTIFACT_SUFFIXES = (".whl", ".tar.gz")


class ReleaseNotesError(ValueError):
    """A missing or invalid release-notes input."""


def _expected_assets(tag: str) -> tuple[str, ...]:
    try:
        return expected_assets(tag)
    except ValueError as exc:
        raise ReleaseNotesError(str(exc)) from exc


def _tag_version(tag: str) -> str:
    if not tag.startswith("v") or SEMVER.match(tag[1:]) is None:
        raise ReleaseNotesError(f"tag must look like vX.Y.Z, got: {tag!r}")
    return tag[1:]


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def sha256_file(path: Path) -> str:
    """Return the lowercase sha256 hex digest of a file."""

    return _file_digest(path)[0]


def artifact_paths(dist: Path) -> list[Path]:
    """Return the regular non-dotfiles directly under dist/ and dist/python/."""

    if not dist.exists():
        raise ReleaseNotesError(f"dist directory does not exist: {dist}")
    if not dist.is_dir():
        raise ReleaseNotesError(f"dist path is not a directory: {dist}")
    if dist.is_symlink():
        raise ReleaseNotesError(f"dist path is a symlink: {dist}")
    found: list[Path] = []
    for directory in (dist, dist / "python"):
        if directory == dist / "python" and not directory.exists():
            continue
        if directory.is_symlink():
            continue
        if not directory.is_dir():
            raise ReleaseNotesError(f"artifact path is not a directory: {directory}")
        try:
            entries = list(directory.iterdir())
        except OSError as exc:
            raise ReleaseNotesError(f"could not read {directory}: {exc}") from exc
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            found.append(entry)
    found.sort(key=lambda path: (path.name, path.parent.name))
    return found


def assets_dir_entries(assets_dir: Path, tag: str) -> dict[str, Path]:
    """Validate a flat release-download directory and return its asset paths."""

    expected = _expected_assets(tag)
    if not assets_dir.exists():
        raise ReleaseNotesError(f"assets directory does not exist: {assets_dir}")
    if assets_dir.is_symlink() or not assets_dir.is_dir():
        raise ReleaseNotesError(f"assets path is not a plain directory: {assets_dir}")
    try:
        entries = list(assets_dir.iterdir())
    except OSError as exc:
        raise ReleaseNotesError(f"could not read assets directory {assets_dir}: {exc}") from exc
    names = [entry.name for entry in entries]
    for entry in entries:
        if entry.is_symlink():
            raise ReleaseNotesError(f"assets directory contains a symlink: {entry}")
        if not entry.is_file():
            raise ReleaseNotesError(f"asset entry is not a regular file: {entry}")
    missing = sorted(set(expected) - set(names))
    unexpected = sorted(set(names) - set(expected))
    if missing or unexpected:
        problems = [f"missing assets: {', '.join(missing)}"] if missing else []
        if unexpected:
            problems.append(f"unexpected assets: {', '.join(unexpected)}")
        raise ReleaseNotesError(f"bad assets for {tag}: " + "; ".join(problems))
    return {entry.name: entry for entry in entries}


def _verify_manifest_assets(
    entries: dict[str, Path], expected: tuple[str, ...], tag: str
) -> None:
    """Verify manifest-listed downloaded assets against the downloaded MANIFEST.json."""

    manifest_path = entries[MANIFEST_NAME]
    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        raise ReleaseNotesError(f"could not read downloaded asset {MANIFEST_NAME}: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ReleaseNotesError(f"invalid manifest at {manifest_path}: not UTF-8 ({exc})") from exc
    except json.JSONDecodeError as exc:
        raise ReleaseNotesError(f"invalid manifest JSON at {manifest_path}: {exc}") from exc
    manifest, problem = _manifest_entries(payload, expected_tag=tag)
    if problem is not None:
        raise ReleaseNotesError(problem)
    for name in SELF_VERIFIED:
        if name in manifest:
            raise ReleaseNotesError(f"invalid manifest: artifact {name!r} is also a self-verified file")
    listed = set(expected) - set(SELF_VERIFIED)
    unexpected = sorted(set(manifest) - listed)
    if unexpected:
        raise ReleaseNotesError(f"invalid manifest: unexpected artifact {', '.join(unexpected)}")
    missing = sorted(listed - set(manifest))
    if missing:
        raise ReleaseNotesError(f"invalid manifest: missing artifact {', '.join(missing)}")
    errors: list[str] = []
    for name in sorted(listed):
        expected_sha, expected_size = manifest[name]
        try:
            actual_sha, actual_size = _file_digest(entries[name])
        except OSError as exc:
            raise ReleaseNotesError(f"could not read downloaded asset {name}: {exc}") from exc
        if actual_size != expected_size:
            errors.append(f"asset {name} bytes mismatch: expected {expected_size}, got {actual_size}")
        if actual_sha != expected_sha:
            errors.append(f"asset {name} sha256 mismatch: expected {expected_sha}, got {actual_sha}")
    try:
        actual_sbom, _ = _file_digest(entries[SBOM_NAME])
    except OSError as exc:
        raise ReleaseNotesError(f"could not read downloaded asset {SBOM_NAME}: {exc}") from exc
    declared_sbom = payload["sbom"]["sha256"]
    if actual_sbom != declared_sbom:
        errors.append(
            f"sbom mismatch: {SBOM_NAME} (manifest sbom.sha256 "
            f"{declared_sbom}, got {actual_sbom})"
        )
    if errors:
        raise ReleaseNotesError("; ".join(errors))


def render_release_notes_from_assets(assets_dir: Path, tag: str, changelog: Path) -> str:
    """Render notes from the flat assets of `gh release download <tag>`."""

    entries = assets_dir_entries(assets_dir, tag)
    expected = _expected_assets(tag)
    _verify_manifest_assets(entries, expected, tag)
    with tempfile.TemporaryDirectory(prefix="janus-release-notes-") as tmp:
        dist = Path(tmp)
        (dist / "python").mkdir()
        for name, path in entries.items():
            target = dist / ("python" if name.endswith(_PYTHON_ARTIFACT_SUFFIXES) else "") / name
            try:
                target.write_bytes(path.read_bytes())
            except OSError as exc:
                raise ReleaseNotesError(f"could not stage asset {path}: {exc}") from exc
        return render_release_notes(dist, tag, changelog)


def render_release_notes(dist: Path, tag: str, changelog: Path) -> str:
    """Render the complete release notes body for TAG."""

    version = _tag_version(tag)
    rows = []
    for path in artifact_paths(dist):
        try:
            digest = sha256_file(path)
        except OSError as exc:
            raise ReleaseNotesError(f"could not read {path}: {exc}") from exc
        rows.append((path.name, digest))
    try:
        section = changelog_section_from_path(changelog, version)
    except ValueError as exc:
        raise ReleaseNotesError(str(exc)) from exc

    lines = [
        f"## Janus {tag}",
        "",
        f"Image: `{IMAGE}:{tag}` (`linux/amd64`, `linux/arm64`).",
        "",
        "| artifact | sha256 |",
        "| --- | --- |",
    ]
    lines.extend(f"| {name} | {digest} |" for name, digest in rows)
    lines.append("")
    lines.append(section)
    return "\n".join(lines) + "\n"


def write_atomic(path: Path, text: str) -> None:
    """Write TEXT to PATH through a temp file in PATH's directory and os.replace()."""

    if path.exists() and not path.is_file():
        raise OSError(f"output path is not a regular file: {path}")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(text, encoding="utf-8", newline="")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--dist", type=Path, help="Directory of release artifacts")
    source.add_argument(
        "--assets-dir",
        type=Path,
        help="Flat directory of assets downloaded for the tag (mutually exclusive with --dist)",
    )
    parser.add_argument("--tag", required=True, help="Release tag, e.g. v0.3.0")
    parser.add_argument("--changelog", type=Path, required=True, help="Path to CHANGELOG.md")
    parser.add_argument("--out", type=Path, help="Write the notes here (default: stdout)")
    args = parser.parse_args(argv)
    try:
        if args.assets_dir is not None:
            text = render_release_notes_from_assets(args.assets_dir, args.tag, args.changelog)
        else:
            text = render_release_notes(args.dist, args.tag, args.changelog)
        if args.out is None:
            sys.stdout.write(text)
        else:
            write_atomic(args.out, text)
    except (ValueError, OSError) as exc:
        print(f"release notes failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
