#!/usr/bin/env python3
"""Render the GitHub release notes from dist/ and CHANGELOG.md.

The notes are the tag's artifact digest table followed by the folded
`## [<version>]` changelog section. Rendering is stdlib-only and offline: the
same inputs always produce the same bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import tempfile
from pathlib import Path

try:  # imported as `scripts.release_notes` (tests, repo root on sys.path)
    from scripts.release import SEMVER, changelog_section_from_path
except ImportError:  # executed as `python3 scripts/release_notes.py`
    from release import SEMVER, changelog_section_from_path

IMAGE = "ghcr.io/hugoxk/janus"
CHUNK = 1024 * 1024


class ReleaseNotesError(ValueError):
    """A missing or invalid release-notes input."""


def _tag_version(tag: str) -> str:
    if not tag.startswith("v") or SEMVER.match(tag[1:]) is None:
        raise ReleaseNotesError(f"tag must look like vX.Y.Z, got: {tag!r}")
    return tag[1:]


def sha256_file(path: Path) -> str:
    """Return the lowercase sha256 hex digest of a file."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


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
    parser.add_argument("--dist", type=Path, required=True, help="Directory of release artifacts")
    parser.add_argument("--tag", required=True, help="Release tag, e.g. v0.3.0")
    parser.add_argument("--changelog", type=Path, required=True, help="Path to CHANGELOG.md")
    parser.add_argument("--out", type=Path, help="Write the notes here (default: stdout)")
    args = parser.parse_args(argv)
    try:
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
