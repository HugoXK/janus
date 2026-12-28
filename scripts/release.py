#!/usr/bin/env python3
"""Check and bump Janus release versions without third-party imports."""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?\Z")
PYPROJECT_VERSION = re.compile(r'(?m)^version\s*=\s*"([^"]+)"')
INIT_VERSION = re.compile(r'(?m)^__version__\s*=\s*"([^"]+)"')
UV_LOCK_VERSION = re.compile(r'^(\s*version\s*=\s*")[^"]*(")')
BUMP_TARGETS = (
    "pyproject.toml",
    "core/janus/__init__.py",
    "dsh-plugin/package.json",
    "dsh-plugin/package-lock.json",
    "uv.lock",
    "CHANGELOG.md",
)


DISTRIBUTION_SUFFIXES = (".whl", ".tar.gz")

CURRENT_OWNER = "HugoXK"
CURRENT_REPO = "janus"
CURRENT_OWNER_ID = "87640074"
CURRENT_REPO_ID = "1469610901"
PYPI_ENVIRONMENT = "pypi"
PYPI_WORKFLOW_REF = ".github/workflows/release.yml"


def pypi_claims(
    tag: str,
    *,
    owner: str | None = None,
    repo: str | None = None,
    owner_id: str | None = None,
    repo_id: str | None = None,
) -> dict[str, str]:
    """Return the GitHub OIDC claims the `publish-pypi` job presents to PyPI.

    Every value is derived from the arguments: this preflight never calls GitHub
    or PyPI. The `sub` claim includes the numeric owner and repository IDs in
    the token GitHub mints, so they default to this repository's observed IDs
    and must be supplied explicitly when `owner` or `repo` changes.
    """

    if not tag or not tag.startswith("v") or not SEMVER.match(tag[1:]):
        raise ValueError(f"invalid release tag {tag!r}: expected v<semantic version>")
    owner = owner or CURRENT_OWNER
    repo = repo or CURRENT_REPO
    if owner == CURRENT_OWNER and repo == CURRENT_REPO:
        owner_id = owner_id or CURRENT_OWNER_ID
        repo_id = repo_id or CURRENT_REPO_ID
    elif not owner_id or not repo_id:
        raise ValueError(
            "a custom --owner/--repo also needs --owner-id and --repo-id "
            "to print the exact OIDC sub claim"
        )
    return {
        "repository": f"{owner}/{repo}",
        "workflow_ref": f"{owner}/{repo}/{PYPI_WORKFLOW_REF}@refs/tags/{tag}",
        "environment": PYPI_ENVIRONMENT,
        "sub": f"repo:{owner}@{owner_id}/{repo}@{repo_id}:environment:{PYPI_ENVIRONMENT}",
    }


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
    lock_path = root / "dsh-plugin/package-lock.json"
    hits.append(
        VersionHit(
            lock_path,
            "package-lock.json",
            _package_lock_version(lock_path),
        )
    )
    return hits


def _package_lock_version(path: Path) -> str:
    """Return the root package version from an npm v3 package-lock.

    `bump_version(write=True)` rewrites `packages[""]["version"]`, so a
    lockfile that lacks that object must be refused during preflight before
    any sibling version file has been written. A top-level `version` alone is
    not enough to prove the tree is writable.
    """

    lock = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(lock, dict):
        raise ValueError(f"{path}: expected a JSON object")
    packages = lock.get("packages")
    if not isinstance(packages, dict):
        raise ValueError(f"{path}: packages must be an object")
    root_package = packages.get("")
    if not isinstance(root_package, dict):
        raise ValueError(f'{path}: packages[""] must be an object')
    version = root_package.get("version")
    if not isinstance(version, str):
        raise ValueError(f'{path}: packages[""].version must be a string')
    return version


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


def _precedence(version: str) -> tuple[int, int, int, tuple]:
    """Return a SemVer precedence key: build metadata is ignored, and a
    pre-release sorts below its release."""
    core = version.split("+", 1)[0]
    base, _, pre = core.partition("-")
    major, minor, patch = (int(part) for part in base.split("."))
    if not pre:
        return (major, minor, patch, (1,))
    identifiers = tuple(
        (0, int(part)) if part.isdigit() else (1, part) for part in pre.split(".")
    )
    return (major, minor, patch, (0, identifiers))


def _uv_lock_root_version_index(lines: list[str]) -> int | None:
    starts = [index for index, line in enumerate(lines) if line.strip() == "[[package]]"]
    ends = starts[1:] + [len(lines)] if starts else []
    for start, end in zip(starts, ends):
        if not any(
            line.strip() == 'source = { editable = "." }' for line in lines[start:end]
        ):
            continue
        for index in range(start, end):
            if UV_LOCK_VERSION.match(lines[index]):
                return index
        break
    return None


def _snapshot_bump_targets(root: Path) -> dict[Path, bytes | None]:
    snapshots: dict[Path, bytes | None] = {}
    for relative in BUMP_TARGETS:
        path = root / relative
        try:
            snapshots[path] = path.read_bytes()
        except FileNotFoundError:
            snapshots[path] = None
    return snapshots


def _restore_bump_targets(snapshots: dict[Path, bytes | None]) -> list[str]:
    failures: list[str] = []
    for path, data in snapshots.items():
        try:
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        except OSError as exc:
            failures.append(f"{path}: {exc}")
    return failures


def bump_version(
    root: Path,
    version: str,
    *,
    write: bool = False,
    changelog_message: str = "",
) -> dict[str, str]:
    if not SEMVER.match(version):
        raise ValueError(f"invalid semantic version: {version}")
    errors = check_versions(root)
    if errors:
        raise ValueError(errors[0])
    current = read_versions(root)[0].value
    if _precedence(version) <= _precedence(current):
        raise ValueError(
            f"target version {version} is not greater than current version {current}"
        )
    lock_path = root / "uv.lock"
    if lock_path.exists():
        lock_lines = lock_path.read_text(encoding="utf-8").splitlines(keepends=True)
        if _uv_lock_root_version_index(lock_lines) is None:
            raise ValueError(f"could not find root package version in {lock_path}")
    changes = {hit.label: f"{hit.value} -> {version}" for hit in read_versions(root)}
    if write:
        snapshots = _snapshot_bump_targets(root)
        try:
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
            errors = check_versions(root)
            values = {hit.value for hit in read_versions(root)}
            if errors or values != {version}:
                raise ValueError(
                    f"version files do not agree on {version} after write: "
                    f"{errors or sorted(values)}"
                )
        except Exception as exc:
            restore_failures = _restore_bump_targets(snapshots)
            if restore_failures:
                raise OSError(
                    f"{exc}; rollback failed: {'; '.join(restore_failures)}"
                ) from exc
            raise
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
    index = _uv_lock_root_version_index(lines)
    if index is None:
        raise ValueError(f"could not find root package version in {path}")
    lines[index] = UV_LOCK_VERSION.sub(
        lambda match: f'{match.group(1)}{version}{match.group(2)}',
        lines[index],
        count=1,
    )
    path.write_text("".join(lines), encoding="utf-8")


def _find_heading(lines: list[str], heading: str) -> int | None:
    for index, line in enumerate(lines):
        if line.strip() == heading or line.startswith(heading + " "):
            return index
    return None


def changelog_section_from_path(path: Path, version: str) -> str:
    """Return the `## [version]` section of an explicit changelog file."""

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
    if not any(line.strip() for line in lines[start + 1 : end]):
        raise ValueError(f"{path} has an empty {heading} section")
    return "\n".join(lines[start:end])


def changelog_section(root: Path, version: str) -> str:
    """Return the `## [version]` section of CHANGELOG.md, without trailing blanks."""

    return changelog_section_from_path(root / "CHANGELOG.md", version)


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


def _refuse_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refusing to stage PyPI distributions")


def stage_pypi(dist: Path, out: Path) -> list[Path]:
    """Move the wheel and sdist into `out`, leaving every other file behind.

    `pypa/gh-action-pypi-publish` runs `twine check` and `twine upload` over
    every entry in `packages-dir`, so handing it a directory that also holds the
    npm tarball, the SBOM or the manifest fails the release. The selection lives
    here instead of a shell glob, refuses symlinks and other non-regular
    candidates before anything moves, and rolls every move back on failure.
    """

    _refuse_symlink(out)
    if out.exists() and not out.is_dir():
        raise ValueError(f"{out} is not a directory")
    out_entries = sorted(out.iterdir()) if out.exists() else []
    for path in out_entries:
        _refuse_symlink(path)
    unexpected = sorted(
        str(path)
        for path in out_entries
        if not path.is_file() or not path.name.endswith(DISTRIBUTION_SUFFIXES)
    )
    if unexpected:
        raise ValueError(
            f"{out} holds files that are not distributions: {', '.join(unexpected)}"
        )
    distributions: list[Path] = []
    for path in sorted(dist.iterdir()):
        _refuse_symlink(path)
        if path.name.endswith(DISTRIBUTION_SUFFIXES):
            if not path.is_file():
                raise ValueError(f"{path} is not a regular file")
            distributions.append(path)
    if not distributions:
        raise ValueError(f"no wheel or sdist in {dist}")
    snapshots = {path: path.read_bytes() for path in distributions}
    prior_out = {path.name: path.read_bytes() for path in out_entries}
    created_out = not out.exists()
    out.mkdir(parents=True, exist_ok=True)
    moved: list[Path] = []
    try:
        for path in distributions:
            path.replace(out / path.name)
            moved.append(path)
    except Exception as exc:
        failures: list[str] = []
        for path in reversed(moved):
            target = out / path.name
            try:
                path.write_bytes(snapshots[path])
                if path.name in prior_out:
                    target.write_bytes(prior_out[path.name])
                else:
                    target.unlink()
            except OSError as rollback_exc:
                failures.append(f"{path}: {rollback_exc}")
        if created_out and not failures and out.exists():
            try:
                out.rmdir()
            except OSError as rollback_exc:
                failures.append(f"{out}: {rollback_exc}")
        if failures:
            raise OSError(f"{exc}; rollback failed: {'; '.join(failures)}") from exc
        raise
    return sorted(out.iterdir())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--bump", metavar="VERSION")
    parser.add_argument("--write", action="store_true", help="Actually modify files")
    parser.add_argument("--message", default="", help="Changelog entry for the bump")
    parser.add_argument(
        "--expect-tag",
        default=None,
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
    parser.add_argument(
        "--pypi-claims",
        action="store_true",
        help="Print the GitHub OIDC claims the release workflow presents to PyPI for TAG",
    )
    parser.add_argument("tag", nargs="?", metavar="TAG", help="Release tag for --pypi-claims")
    parser.add_argument("--tag", dest="tag_option", metavar="TAG", help="Release tag")
    parser.add_argument("--owner", default=CURRENT_OWNER, help="Repository owner")
    parser.add_argument("--repo", default=CURRENT_REPO, help="Repository name")
    parser.add_argument("--owner-id", help="Numeric owner ID for the OIDC sub claim")
    parser.add_argument("--repo-id", help="Numeric repository ID for the OIDC sub claim")
    args = parser.parse_args(argv)
    mode_flags = [
        flag
        for flag, active in (
            ("--bump", args.bump is not None),
            ("--changelog-section", args.changelog_section is not None),
            ("--stage-pypi", args.stage_pypi is not None),
            ("--pypi-claims", args.pypi_claims),
        )
        if active
    ]
    if args.pypi_claims and (
        args.write or args.bump is not None or args.changelog_section is not None
        or args.stage_pypi is not None or args.expect_tag is not None
    ):
        print("--pypi-claims cannot be combined with --write, --bump, --changelog-section, --stage-pypi or --expect-tag", file=sys.stderr)
        return 2
    if len(mode_flags) > 1:
        print(f"{' and '.join(mode_flags)} cannot be combined", file=sys.stderr)
        return 2
    if args.expect_tag is not None and (
        args.bump is not None or args.write
        or args.changelog_section is not None or args.stage_pypi is not None
    ):
        print("--expect-tag cannot be combined with --bump, --write, --changelog-section or --stage-pypi", file=sys.stderr)
        return 2
    if args.write and (args.changelog_section is not None or args.stage_pypi is not None):
        print("--write cannot be combined with --changelog-section or --stage-pypi", file=sys.stderr)
        return 2
    if args.write and args.bump is None:
        print("--write requires --bump", file=sys.stderr)
        return 2
    if args.expect_tag is not None:
        expected = args.expect_tag.removeprefix("v")
        if not expected or not SEMVER.match(expected):
            print(
                f"--expect-tag must be a full semantic version after an optional "
                f"leading 'v', got {args.expect_tag!r}",
                file=sys.stderr,
            )
            return 2
    if args.changelog_section is not None and not args.changelog_section.strip():
        print(
            f"--changelog-section must be a non-empty version, got {args.changelog_section!r}",
            file=sys.stderr,
        )
        return 2
    root = args.root.resolve()
    if args.pypi_claims:
        tag = args.tag_option if args.tag_option is not None else args.tag
        if args.tag is not None and args.tag_option is not None and args.tag != args.tag_option:
            print("--pypi-claims: give one tag, positionally or with --tag", file=sys.stderr)
            return 2
        if tag is None:
            try:
                tag = "v" + _regex_version(root / "pyproject.toml", PYPROJECT_VERSION)
            except (OSError, ValueError) as exc:
                print(f"pypi claims failed: cannot read the current version: {exc}", file=sys.stderr)
                return 2
        try:
            claims = pypi_claims(
                tag, owner=args.owner, repo=args.repo,
                owner_id=args.owner_id, repo_id=args.repo_id,
            )
        except ValueError as exc:
            print(f"pypi claims failed: {exc}", file=sys.stderr)
            return 2
        for key, value in claims.items():
            print(f"{key}: {value}")
        return 0
    if args.changelog_section is not None:
        try:
            print(changelog_section(root, args.changelog_section))
        except ValueError as exc:
            print(f"changelog section failed: {exc}", file=sys.stderr)
            return 2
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
    if args.expect_tag is not None:
        expected = args.expect_tag.removeprefix("v")
        if version != expected:
            print(
                f"tag {args.expect_tag} does not match version {version}",
                file=sys.stderr,
            )
            return 1
    print(f"versions ok: {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
