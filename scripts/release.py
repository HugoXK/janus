#!/usr/bin/env python3
"""Check and bump Janus release versions without third-party imports."""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$")
PYPROJECT_VERSION = re.compile(r'(?m)^version\s*=\s*"([^"]+)"')
INIT_VERSION = re.compile(r'(?m)^__version__\s*=\s*"([^"]+)"')
UV_LOCK_VERSION = re.compile(r'^(\s*version\s*=\s*")[^"]*(")')


DISTRIBUTION_SUFFIXES = (".whl", ".tar.gz")


@dataclass(frozen=True)
class VersionHit:
    path: Path
    label: str
    value: str


def read_versions(root: Path) -> list[VersionHit]:
    hits = [
        VersionHit(
            root / "pyproject.toml",
            "pyproject.toml [project].version",
            _regex_version(root / "pyproject.toml", PYPROJECT_VERSION),
        ),
        VersionHit(
            root / "core/janus/__init__.py",
            "core/janus/__init__.py __version__",
            _regex_version(root / "core/janus/__init__.py", INIT_VERSION),
        ),
    ]
    package = json.loads((root / "dsh-plugin/package.json").read_text(encoding="utf-8"))
    hits.append(VersionHit(root / "dsh-plugin/package.json", "package.json", package["version"]))
    lock = json.loads((root / "dsh-plugin/package-lock.json").read_text(encoding="utf-8"))
    hits.append(
        VersionHit(
            root / "dsh-plugin/package-lock.json",
            "package-lock.json",
            lock.get("version") or lock["packages"][""]["version"],
        )
    )
    return hits


def _regex_version(path: Path, pattern: re.Pattern[str]) -> str:
    match = pattern.search(path.read_text(encoding="utf-8"))
    if match is None:
        raise ValueError(f"could not find version in {path}")
    return match.group(1)


def check_versions(root: Path) -> list[str]:
    hits = read_versions(root)
    values = {hit.value for hit in hits}
    if len(values) != 1:
        return [
            "version mismatch: " + ", ".join(f"{hit.label}={hit.value}" for hit in hits)
        ]
    version = hits[0].value
    if not SEMVER.match(version):
        return [f"invalid semantic version: {version}"]
    return []


def _replace_once(path: Path, pattern: re.Pattern[str], version: str) -> None:
    text = path.read_text(encoding="utf-8")
    replaced, count = pattern.subn(
        lambda match: match.group(0).replace(match.group(1), version),
        text,
        count=1,
    )
    if count != 1:
        raise ValueError(f"could not replace version in {path}")
    path.write_text(replaced, encoding="utf-8")


def bump_version(
    root: Path,
    version: str,
    *,
    write: bool = False,
    changelog_message: str = "",
) -> dict[str, str]:
    if not SEMVER.match(version):
        raise ValueError(f"invalid semantic version: {version}")
    changes = {hit.label: f"{hit.value} -> {version}" for hit in read_versions(root)}
    if write:
        _replace_once(root / "pyproject.toml", PYPROJECT_VERSION, version)
        _replace_once(root / "core/janus/__init__.py", INIT_VERSION, version)
        for name in ("package.json", "package-lock.json"):
            path = root / "dsh-plugin" / name
            payload = json.loads(path.read_text(encoding="utf-8"))
            if name == "package-lock.json":
                payload["version"] = version
                payload["packages"][""]["version"] = version
            else:
                payload["version"] = version
            path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        _update_uv_lock(root, version)
        _update_changelog(root / "CHANGELOG.md", version, changelog_message)
    return changes


def _update_uv_lock(root: Path, version: str) -> None:
    """Keep the `uv.lock` root package version in step with the release.

    `--locked` rejects a lock whose editable root package still carries the
    previous version. Only that root entry is rewritten; a dependency with the
    same distribution name must keep its own version.
    """

    path = root / "uv.lock"
    if not path.exists():
        return
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    starts = [index for index, line in enumerate(lines) if line.strip() == "[[package]]"]
    ends = starts[1:] + [len(lines)] if starts else []
    for start, end in zip(starts, ends):
        if not any(
            line.strip() == 'source = { editable = "." }' for line in lines[start:end]
        ):
            continue
        for index in range(start, end):
            replaced, count = UV_LOCK_VERSION.subn(
                lambda match: f'{match.group(1)}{version}{match.group(2)}',
                lines[index],
                count=1,
            )
            if count:
                lines[index] = replaced
                path.write_text("".join(lines), encoding="utf-8")
                return
        break
    raise ValueError(f"could not find root package version in {path}")


def _find_heading(lines: list[str], heading: str) -> int | None:
    for index, line in enumerate(lines):
        if line.strip() == heading or line.startswith(heading + " "):
            return index
    return None


def changelog_section(root: Path, version: str) -> str:
    """Return the `## [version]` section of CHANGELOG.md, without trailing blanks."""

    path = root / "CHANGELOG.md"
    heading = f"## [{version}]"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ValueError(f"could not read {path}: {exc}") from exc
    start = _find_heading(lines, heading)
    if start is None:
        raise ValueError(f"{path} has no {heading} section")
    end = next(
        (index for index in range(start + 1, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[start:end])


def _update_changelog(path: Path, version: str, message: str) -> None:
    heading = f"## [{version}]"
    text = path.read_text(encoding="utf-8") if path.exists() else "# Changelog\n"
    lines = text.splitlines()
    if _find_heading(lines, heading) is not None:
        return
    intro = message or "Release " + version
    unreleased = _find_heading(lines, "## [Unreleased]")
    if unreleased is not None:
        end = next(
            (
                index
                for index in range(unreleased + 1, len(lines))
                if lines[index].startswith("## ")
            ),
            len(lines),
        )
        body = lines[unreleased + 1 : end]
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        section = [heading, "", intro]
        if body:
            section += ["", *body]
        lines[unreleased:end] = [lines[unreleased], "", *section, ""]
        path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return
    entry = f"{heading}\n\n{intro}\n\n"
    insert_at = 1 if lines and lines[0].startswith("# ") else 0
    lines.insert(insert_at, "\n" + entry.rstrip())
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def stage_pypi(dist: Path, out: Path) -> list[Path]:
    """Move the wheel and sdist into `out`, leaving every other file behind.

    `pypa/gh-action-pypi-publish` runs `twine check` and `twine upload` over
    every entry in `packages-dir`, so handing it a directory that also holds the
    npm tarball, the SBOM or the manifest fails the release. The selection lives
    here instead of a shell glob, and it refuses an `out` that would hold
    anything which is not a distribution.
    """

    out.mkdir(parents=True, exist_ok=True)
    unexpected = sorted(
        path.name
        for path in out.iterdir()
        if not path.is_file() or not path.name.endswith(DISTRIBUTION_SUFFIXES)
    )
    if unexpected:
        raise ValueError(
            f"{out} holds files that are not distributions: {', '.join(unexpected)}"
        )
    distributions = sorted(
        path
        for path in dist.iterdir()
        if path.is_file() and path.name.endswith(DISTRIBUTION_SUFFIXES)
    )
    if not distributions:
        raise ValueError(f"no wheel or sdist in {dist}")
    for path in distributions:
        path.replace(out / path.name)
    return sorted(out.iterdir())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--bump", metavar="VERSION")
    parser.add_argument("--write", action="store_true", help="Actually modify files")
    parser.add_argument("--message", default="", help="Changelog entry for the bump")
    parser.add_argument(
        "--expect-tag",
        default="",
        help="Fail unless the package version matches this release tag",
    )
    parser.add_argument(
        "--stage-pypi",
        type=Path,
        metavar="DIR",
        help="Move the wheel and sdist from dist/ into DIR for the PyPI upload",
    )
    parser.add_argument(
        "--changelog-section",
        metavar="VERSION",
        help="Print the CHANGELOG.md section for VERSION (for the GitHub release body)",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.changelog_section:
        try:
            print(changelog_section(root, args.changelog_section))
        except ValueError as exc:
            print(f"changelog section failed: {exc}", file=sys.stderr)
            return 1
        return 0
    # Staging only moves files, so it runs before the version check rather than
    # depending on the version files being present.
    if args.stage_pypi:
        out = args.stage_pypi if args.stage_pypi.is_absolute() else root / args.stage_pypi
        try:
            staged = stage_pypi(root / "dist", out)
        except (OSError, ValueError) as exc:
            print(f"pypi staging failed: {exc}", file=sys.stderr)
            return 1
        for path in staged:
            print(f"pypi: {path}")
        return 0
    try:
        if args.bump:
            changes = bump_version(
                root, args.bump, write=args.write, changelog_message=args.message
            )
            for label, change in changes.items():
                print(f"{label}: {change}")
            if not args.write:
                print("dry-run: pass --write to modify files")
            return 0
        errors = check_versions(root)
    except (OSError, ValueError, KeyError) as exc:
        print(f"release check failed: {exc}", file=sys.stderr)
        return 1
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    version = read_versions(root)[0].value
    expected = args.expect_tag.removeprefix("v")
    if expected and version != expected:
        print(
            f"tag {args.expect_tag} does not match version {version}",
            file=sys.stderr,
        )
        return 1
    print(f"versions ok: {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
