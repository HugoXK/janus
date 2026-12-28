"""Deterministic release manifest and install-side verification.

The manifest is the link between what a release build produced and what a user
installs: every file under ``dist/`` gets a ``{path, sha256, bytes}`` entry, the
SBOM gets its own digest, and the four places that carry a version are read so
the manifest names one version instead of a guess.

Two properties are deliberate, and everything else follows from them:

* **Clock-free and content-addressed.** No ``timestamp`` is written, entries are
  sorted by path, and keys are sorted on dump. Two runs over the same ``dist/``
  produce byte-identical files, so a manifest diff is a real change.
* **Fail closed.** A missing SBOM, an empty ``dist/``, an inconsistent version —
  each raises :class:`ReleaseError` before anything is written, so a half
  manifest never reaches a release.

Signing and the install-side check live in :mod:`janus.release_sign`, which is
standard-library only: the job that holds the signing key runs no dependency
tree (#453). This module re-exports that surface unchanged, so
``janus release manifest|verify`` keeps behaving exactly as before.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import SCHEMA_VERSION
from .release_sign import (
    DEFAULT_KEY_ENV,
    MANIFEST_NAME,
    MANIFEST_VERSION,
    NON_ARTIFACTS,
    SBOM_NAME,
    SIGNATURE_ALGORITHM,
    SIGNATURE_NAME,
    ReleaseError,
    _file_digest,
    _normalise_tag,
    _safe_target,
    dump_manifest,
    dump_signature,
    read_signing_key,
    release_files,
    sign_manifest_bytes,
    validate_expected_tag,
    verify_dist,
    write_signature,
)

# The signing/verification surface is re-exported so `janus.release` keeps its
# public names after the split; the list also marks them as used for the linter.
__all__ = [
    "DEFAULT_KEY_ENV",
    "MANIFEST_NAME",
    "MANIFEST_VERSION",
    "NON_ARTIFACTS",
    "SBOM_NAME",
    "SIGNATURE_ALGORITHM",
    "SIGNATURE_NAME",
    "ReleaseError",
    "ReleaseVersions",
    "_file_digest",
    "_normalise_tag",
    "_safe_target",
    "build_manifest",
    "dump_manifest",
    "dump_signature",
    "read_release_versions",
    "read_signing_key",
    "release_files",
    "sign_manifest_bytes",
    "validate_expected_tag",
    "verify_dist",
    "write_manifest",
    "write_signature",
]

_INIT_VERSION = re.compile(r'(?m)^__version__\s*=\s*"([^"]+)"')
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$")


@dataclass(frozen=True)
class ReleaseVersions:
    """The one version a release claims, seen from every place that stores it."""

    python: str
    npm: str
    schema: str
    tag: str

    def as_dict(self) -> dict[str, str]:
        return {
            "python": self.python,
            "npm": self.npm,
            "schema": self.schema,
            "tag": self.tag,
        }


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ReleaseError(f"missing: {path}") from exc
    except OSError as exc:
        raise ReleaseError(f"could not read {path}: {exc}") from exc


def _json_version(path: Path) -> str:
    try:
        payload = json.loads(_read_text(path))
    except json.JSONDecodeError as exc:
        raise ReleaseError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ReleaseError(f"invalid version file: {path} is not a JSON object")
    if path.name == "package-lock.json":
        packages = payload.get("packages")
        locked = None
        if isinstance(packages, dict):
            root_package = packages.get("")
            if isinstance(root_package, dict):
                locked = root_package.get("version")
        value = payload.get("version") or locked
    else:
        value = payload.get("version")
    if not isinstance(value, str) or not value:
        raise ReleaseError(f"missing version in {path}")
    return value


def read_release_versions(root: Path, *, tag: str = "") -> ReleaseVersions:
    """Read the version from all four holders and refuse to disagree.

    The same four files ``scripts/release.py`` validates are read here, so a
    manifest can never name a version the release check would reject.
    """

    root = Path(root)
    pyproject_path = root / "pyproject.toml"
    try:
        pyproject = tomllib.loads(_read_text(pyproject_path))
    except tomllib.TOMLDecodeError as exc:
        raise ReleaseError(f"invalid TOML in {pyproject_path}: {exc}") from exc
    project = pyproject.get("project") if isinstance(pyproject, dict) else None
    python_version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(python_version, str) or not python_version:
        raise ReleaseError(f"missing version in {pyproject_path}")

    init_path = root / "core" / "janus" / "__init__.py"
    match = _INIT_VERSION.search(_read_text(init_path))
    if match is None:
        raise ReleaseError(f"missing version in {init_path}")

    npm_version = _json_version(root / "dsh-plugin" / "package.json")
    lock_version = _json_version(root / "dsh-plugin" / "package-lock.json")

    seen = {
        "pyproject.toml [project].version": python_version,
        "core/janus/__init__.py __version__": match.group(1),
        "dsh-plugin/package.json": npm_version,
        "dsh-plugin/package-lock.json": lock_version,
    }
    if len(set(seen.values())) != 1:
        detail = ", ".join(f"{label}={value}" for label, value in seen.items())
        raise ReleaseError(f"version mismatch: {detail}")
    if not _SEMVER.match(python_version):
        raise ReleaseError(f"invalid semantic version: {python_version}")

    return ReleaseVersions(
        python=python_version,
        npm=npm_version,
        schema=str(SCHEMA_VERSION),
        tag=tag or f"v{python_version}",
    )

def build_manifest(dist: Path, *, root: Path = Path("."), tag: str = "") -> dict[str, Any]:
    """Build the manifest payload from ``dist/``, without writing anything."""

    dist = Path(dist)
    files = release_files(dist)
    if not [path for path in files if path.name != SBOM_NAME]:
        raise ReleaseError(f"--dist has no release artifacts besides {SBOM_NAME}: {dist}")
    sbom_path = dist / SBOM_NAME
    if not sbom_path.is_file():
        raise ReleaseError(f"missing: {SBOM_NAME} (run scripts/generate_sbom.py first)")

    versions = read_release_versions(root, tag=tag)
    artifacts = []
    try:
        for path in files:
            digest, size = _file_digest(path)
            artifacts.append(
                {
                    "path": path.relative_to(dist).as_posix(),
                    "sha256": digest,
                    "bytes": size,
                }
            )
        sbom_digest, _ = _file_digest(sbom_path)
    except OSError as exc:
        raise ReleaseError(f"could not read an artifact: {exc}") from exc
    return {
        "manifest_version": MANIFEST_VERSION,
        "sbom": {"path": SBOM_NAME, "sha256": sbom_digest},
        "versions": versions.as_dict(),
        "artifacts": artifacts,
    }

def write_manifest(
    dist: Path, out: Path, *, root: Path = Path("."), tag: str = ""
) -> dict[str, Any]:
    """Write the manifest, or raise with nothing written.

    The bytes go to a hidden temporary file next to ``out`` and are moved into
    place with :func:`os.replace`, so an interrupted or failing write leaves
    either the previous manifest or no manifest — never a truncated one.
    """

    payload = build_manifest(dist, root=root, tag=tag)
    out = Path(out)
    tmp = out.with_name(f".{out.name}.tmp")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(dump_manifest(payload))
        os.replace(tmp, out)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise ReleaseError(f"could not write {out}: {exc}") from exc
    return payload
