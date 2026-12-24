#!/usr/bin/env python3
"""Verify uploaded GitHub Release assets against the signed MANIFEST.json (#996).

``publish-github`` re-downloads the assets it just uploaded and hands the flat
download directory plus the job's ``signed-dist`` directory to this script. It
is standard-library only and never calls the network: the caller downloads the
release, the script checks the bytes.

Every manifest artifact is matched by basename to one downloaded asset and its
sha256 and byte count must agree with the manifest. ``MANIFEST.json`` and
``MANIFEST.sig`` are not listed in their own manifest, so they are matched by
bytes against the same files in ``--dist``. A manifest entry missing from the
release, a mismatch, or any unexpected extra asset is reported with the asset
name; exit code 1 means the upload disagrees with the manifest and exit code 2
means the inputs (directory, manifest, malformed entry) are unreadable. A
malformed manifest entry includes a digest that is not 64 lowercase hex digits
and a path outside the manifest's two shapes (a root-level name, or a
``python/<wheel|sdist>`` entry).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

MANIFEST_NAME = "MANIFEST.json"
SIGNATURE_NAME = "MANIFEST.sig"
SBOM_NAME = "SBOM.json"
MANIFEST_VERSION = 1
SELF_VERIFIED = (MANIFEST_NAME, SIGNATURE_NAME)
_SHA256_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_TAG_PATTERN = re.compile(
    r"^v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$"
)
_PYTHON_ARTIFACT_SUFFIXES = (".whl", ".tar.gz")


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


@dataclass(frozen=True)
class UploadCheck:
    ok: bool
    errors: tuple[str, ...]
    checked: tuple[str, ...]
    exit_code: int


def _input_error(message: str) -> UploadCheck:
    return UploadCheck(ok=False, errors=(message,), checked=(), exit_code=2)


def _valid_artifact_path(relative: str) -> bool:
    """Only root-level names and ``python/<wheel|sdist>`` are valid shapes."""

    if "\\" in relative or "\x00" in relative or relative.startswith("/"):
        return False
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    name = parts[-1]
    if len(parts) == 1:
        return not name.endswith(_PYTHON_ARTIFACT_SUFFIXES)
    if len(parts) == 2 and parts[0] == "python":
        return name.endswith(_PYTHON_ARTIFACT_SUFFIXES)
    return False


def _manifest_top_level_problem(payload: Any) -> str | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
        return f"invalid manifest: {MANIFEST_NAME} has no artifacts list"
    version = payload.get("manifest_version")
    if isinstance(version, bool) or version != MANIFEST_VERSION:
        return (
            f"invalid manifest: {MANIFEST_NAME} manifest_version must be "
            f"{MANIFEST_VERSION}, got {version!r}"
        )
    sbom = payload.get("sbom")
    if not isinstance(sbom, dict):
        return f"invalid manifest: {MANIFEST_NAME} has no sbom object"
    if sbom.get("path") != SBOM_NAME:
        return (
            f"invalid manifest: {MANIFEST_NAME} sbom.path must be "
            f"{SBOM_NAME!r}, got {sbom.get('path')!r}"
        )
    sbom_sha = sbom.get("sha256")
    if not isinstance(sbom_sha, str) or _SHA256_DIGEST.fullmatch(sbom_sha) is None:
        return (
            f"invalid manifest: {MANIFEST_NAME} sbom.sha256 must be a "
            "lowercase 64-hex digest"
        )
    versions = payload.get("versions")
    if not isinstance(versions, dict):
        return f"invalid manifest: {MANIFEST_NAME} has no versions object"
    tag = versions.get("tag")
    if not isinstance(tag, str) or _TAG_PATTERN.fullmatch(tag) is None:
        return (
            f"invalid manifest: {MANIFEST_NAME} versions.tag must look like "
            f"vX.Y.Z, got {tag!r}"
        )
    return None


def _manifest_entries(
    payload: Any, *, expected_tag: str | None = None
) -> tuple[dict[str, tuple[str, int]], str | None]:
    problem = _manifest_top_level_problem(payload)
    if problem is not None:
        return {}, problem
    if expected_tag is not None:
        tag = payload["versions"]["tag"]
        if tag != expected_tag:
            return {}, (
                f"invalid manifest: {MANIFEST_NAME} versions.tag {tag!r} "
                f"does not match --tag {expected_tag!r}"
            )
    expected: dict[str, tuple[str, int]] = {}
    for index, entry in enumerate(payload["artifacts"]):
        if not isinstance(entry, dict):
            return {}, f"invalid manifest: artifact {index} is not an object"
        relative = entry.get("path")
        sha256 = entry.get("sha256")
        size = entry.get("bytes")
        if not isinstance(relative, str) or not relative:
            return {}, f"invalid manifest: artifact {index} has no path"
        if not isinstance(sha256, str) or not sha256:
            return {}, f"invalid manifest: {relative} has no sha256 digest"
        if _SHA256_DIGEST.fullmatch(sha256) is None:
            return {}, f"invalid manifest: {relative} has an invalid sha256 digest"
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return {}, f"invalid manifest: {relative} has no byte count"
        if not _valid_artifact_path(relative):
            return {}, f"invalid manifest: {relative} has an invalid artifact path"
        name = PurePosixPath(relative).name
        if not name:
            return {}, f"invalid manifest: {relative} has no basename"
        if name in expected:
            return {}, f"invalid manifest: duplicate artifact basename {name!r}"
        expected[name] = (sha256, size)
    return expected, None


def verify_upload(assets: Path, dist: Path) -> UploadCheck:
    """Check the flat downloaded ``assets`` directory against ``dist``."""

    assets = Path(assets)
    dist = Path(dist)
    if not assets.is_dir():
        return _input_error(f"--assets is not a directory: {assets}")
    if not dist.is_dir():
        return _input_error(f"--dist is not a directory: {dist}")

    manifest_path = dist / MANIFEST_NAME
    try:
        raw = manifest_path.read_bytes()
    except FileNotFoundError:
        return _input_error(f"missing manifest: {manifest_path}")
    except OSError as exc:
        return _input_error(f"could not read {manifest_path}: {exc}")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        return _input_error(f"invalid manifest at {manifest_path}: not UTF-8 ({exc})")
    except json.JSONDecodeError as exc:
        return _input_error(f"invalid manifest JSON at {manifest_path}: {exc}")

    expected, problem = _manifest_entries(payload)
    if problem is not None:
        return _input_error(problem)

    # MANIFEST.json and MANIFEST.sig cannot contain their own digest in the
    # manifest; their uploaded bytes must equal the signed-dist copies instead.
    for name in SELF_VERIFIED:
        local = dist / name
        if name in expected:
            return _input_error(f"invalid manifest: artifact {name!r} is also a self-verified file")
        if not local.is_file():
            return _input_error(f"missing local asset: {local}")
        try:
            digest, size = _file_digest(local)
        except OSError as exc:
            return _input_error(f"could not read {local}: {exc}")
        expected[name] = (digest, size)

    downloaded: dict[str, Path] = {}
    errors: list[str] = []
    for path in sorted(assets.iterdir(), key=lambda entry: entry.name):
        name = path.name
        if path.is_symlink() or not path.is_file():
            errors.append(f"unexpected asset: {name} (not a regular file)")
            continue
        downloaded[name] = path
        if name not in expected:
            errors.append(f"unexpected asset: {name}")

    for name in sorted(expected):
        expected_sha, expected_size = expected[name]
        path = downloaded.get(name)
        if path is None:
            errors.append(f"missing asset: {name}")
            continue
        try:
            actual_sha, actual_size = _file_digest(path)
        except OSError as exc:
            return _input_error(f"could not read downloaded asset {name}: {exc}")
        if actual_size != expected_size:
            errors.append(
                f"asset {name} bytes mismatch: expected {expected_size}, got {actual_size}"
            )
        if actual_sha != expected_sha:
            errors.append(
                f"asset {name} sha256 mismatch: expected {expected_sha}, got {actual_sha}"
            )

    sbom_path = downloaded.get(SBOM_NAME)
    if sbom_path is not None:
        try:
            actual_sbom, _ = _file_digest(sbom_path)
        except OSError as exc:
            return _input_error(f"could not read downloaded asset {SBOM_NAME}: {exc}")
        declared_sbom = payload["sbom"]["sha256"]
        if actual_sbom != declared_sbom:
            errors.append(
                f"sbom mismatch: {SBOM_NAME} (manifest sbom.sha256 "
                f"{declared_sbom}, got {actual_sbom})"
            )

    ok = not errors
    checked = tuple(sorted(expected)) if ok else tuple(sorted(set(downloaded) & set(expected)))
    return UploadCheck(ok=ok, errors=tuple(errors), checked=checked, exit_code=0 if ok else 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True, help="signed-dist directory with MANIFEST.json")
    parser.add_argument("--assets", type=Path, required=True, help="directory of downloaded release assets")
    args = parser.parse_args(argv)

    check = verify_upload(args.assets, args.dist)
    if check.ok:
        print(f"ok: {len(check.checked)} release assets match MANIFEST.json")
        return 0
    if check.exit_code == 2:
        for error in check.errors:
            print(f"error: {error}", file=sys.stderr)
        return 2
    for error in check.errors:
        print(f"error: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
