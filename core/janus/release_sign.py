"""Signing and verification for the release manifest, standard library only.

The job that holds ``JANUS_RELEASE_KEY`` must not execute the project's
dependency tree (#453): signing and the install-side check therefore live here,
and this module imports nothing outside the standard library. ``janus.release``
re-exports every name below, so ``janus release manifest|verify`` and the
``scripts/sign-manifest.py`` entry point run one implementation of the HMAC
envelope and of the dist-vs-manifest comparison.

The properties are the ones :mod:`janus.release` documented before the split: the
signature covers the manifest *file bytes* (a tool that never rebuilt the
manifest can still check it), and an absent or empty key fails closed.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

MANIFEST_NAME = "MANIFEST.json"
SIGNATURE_NAME = "MANIFEST.sig"
SBOM_NAME = "SBOM.json"
MANIFEST_VERSION = 1
SIGNATURE_ALGORITHM = "hmac-sha256"
DEFAULT_KEY_ENV = "JANUS_RELEASE_KEY"
NON_ARTIFACTS = frozenset({MANIFEST_NAME, SIGNATURE_NAME})
# A digest is lowercase hex sha256 and nothing else: anything outside that shape
# is bad input (exit 2), never a comparison. Handing arbitrary text to
# ``hmac.compare_digest`` raises ``TypeError`` for non-ASCII, which would turn a
# malformed signature file into a traceback inside the install-side verifier.
_SHA256_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
# A release tag must be a whole semantic version (optional ``v`` prefix):
# ``$`` alone matches before a trailing newline and lets a malformed tag reach
# the comparison as a tag-mismatch verdict instead of bad input.
_SEMVER = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?\Z"
)


class ReleaseError(Exception):
    """A fail-closed problem with the release inputs or an output path."""

def _file_digest(path: Path) -> tuple[str, int]:
    """Stream ``path`` once and return ``(sha256 hex, byte count)``."""

    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        return digest, handle.tell()

def _safe_target(dist: Path, relative: str) -> Path | None:
    """Resolve a manifest path inside ``dist``, or return ``None`` when it escapes.

    The manifest is the untrusted side of an install-side check, so a path that
    is absolute, carries a ``..`` component, or resolves outside ``dist/``
    (a symlinked parent counts) must never be opened: the verifier's read set is
    the directory it claims to verify.
    """

    candidate = PurePosixPath(relative)
    if not candidate.parts or candidate.is_absolute() or ".." in candidate.parts:
        return None
    target = dist / candidate
    try:
        target.resolve().relative_to(dist.resolve())
    except (OSError, RuntimeError, ValueError):
        # RuntimeError is how pathlib reports a symlink loop on Python 3.11/3.12.
        return None
    try:
        os.stat(target)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            # Python 3.13+ can return a path through a cycle instead of raising,
            # so the resolver above does not see it; ``stat(2)`` still reports
            # ELOOP. Any other errno is a missing or unreadable file, which is a
            # verdict rather than bad input and keeps the ``missing:`` path.
            return None
    return target

def release_files(dist: Path) -> list[Path]:
    """Every file that belongs in the manifest, sorted by POSIX relative path.

    The manifest and its signature are excluded by their top-level names: a file
    cannot contain its own digest, and a signature covers the manifest. Symlinks
    are skipped rather than followed so a link outside ``dist/`` cannot smuggle
    in a digest. Hidden files and directories are skipped too: ``uv build``
    leaves a ``dist/.gitignore`` marker, while the workflow uploads ``dist/*``,
    which never carries dotfiles — declaring one would make a release that was
    built and shipped by the documented flow fail its own install-side check.
    """

    dist = Path(dist)
    if not dist.is_dir():
        raise ReleaseError(f"--dist is not a directory: {dist}")
    files = []
    for path in dist.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(dist)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if len(relative.parts) == 1 and relative.name in NON_ARTIFACTS:
            continue
        files.append(path)
    return sorted(files, key=lambda path: path.relative_to(dist).as_posix())

def dump_manifest(payload: dict[str, Any]) -> bytes:
    """Canonical bytes: sorted keys, two-space indent, one trailing newline."""

    text = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    return text.encode("utf-8")

def read_signing_key(
    env_name: str = DEFAULT_KEY_ENV, *, environ: Mapping[str, str] | None = None
) -> bytes:
    """Read the HMAC key from ``env_name``; an absent or empty value fails closed.

    The key is returned to the caller and never printed: callers must not put it
    in an error message, a report field, a file or a log line. The name of the
    variable is reported instead, so an operator knows what to set.
    """

    source = os.environ if environ is None else environ
    value = source.get(env_name, "")
    if not value:
        raise ReleaseError(f"{env_name} is not set")
    return value.encode("utf-8")

def sign_manifest_bytes(manifest: bytes, key: bytes, *, key_id: str = "default") -> dict[str, str]:
    """Sign manifest bytes; the envelope mirrors :class:`janus.share.signing`."""

    return {
        "algorithm": SIGNATURE_ALGORITHM,
        "digest": hmac.new(key, manifest, hashlib.sha256).hexdigest(),
        "key_id": key_id,
    }

def dump_signature(payload: Mapping[str, str]) -> bytes:
    """Canonical signature bytes: same dump rules as the manifest."""

    return dump_manifest(dict(payload))

def write_signature(
    manifest_path: Path, out: Path, *, key: bytes, key_id: str = "default"
) -> dict[str, str]:
    """Write ``out`` over the current bytes of ``manifest_path``, or nothing.

    The signature covers the manifest *file bytes*, so it can be produced and
    checked by a tool that never rebuilt the manifest. The write is atomic for
    the same reason :func:`write_manifest` is: no half signature reaches a
    release.
    """

    manifest_path = Path(manifest_path)
    try:
        manifest = manifest_path.read_bytes()
    except FileNotFoundError as exc:
        raise ReleaseError(f"missing: {manifest_path}") from exc
    except OSError as exc:
        raise ReleaseError(f"could not read {manifest_path}: {exc}") from exc
    payload = sign_manifest_bytes(manifest, key, key_id=key_id)
    out = Path(out)
    tmp = out.with_name(f".{out.name}.tmp")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(dump_signature(payload))
        os.replace(tmp, out)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise ReleaseError(f"could not write {out}: {exc}") from exc
    return payload

def _normalise_tag(value: str) -> str:
    return value[1:] if value.startswith("v") else value

def validate_expected_tag(value: str) -> str:
    """Return the version part of ``--expect-tag``, or raise ``ReleaseError``.

    The expected tag is bad input unless it is one full semantic version with
    an optional leading ``v``: whitespace, a trailing newline, a bare ``v`` or
    a double prefix must exit 2 rather than become a tag-mismatch verdict.
    """

    expected = _normalise_tag(value) if isinstance(value, str) else ""
    if not _SEMVER.match(expected):
        raise ReleaseError(
            f"--expect-tag must be a full semantic version after an optional "
            f"leading 'v', got {value!r}"
        )
    return expected

def verify_dist(
    dist: Path,
    manifest_path: Path,
    *,
    expect_tag: str | None = None,
    signature_path: Path | None = None,
    key: bytes | None = None,
    asymmetric_signature_path: Path | None = None,
    public_key_path: Path | None = None,
) -> dict[str, Any]:
    """Compare ``dist/`` against a manifest and report every disagreement.

    The report is a verdict, not an exception: ``ok`` is false and ``errors``
    names each problem, so an install script can print them all at once instead
    of fixing one at a time. Only an unreadable or structurally unusable
    manifest raises: a format we do not understand, a ``sbom.path`` that is not
    the SBOM, or a manifest with no ``artifacts`` list is bad input (exit 2),
    while everything comparing bytes is a verdict (exit 1).

    ``input_errors`` names the manifest-level defects that were reported as
    verdict lines anyway: an artifact path that is absolute, carries ``..``, or
    resolves outside ``dist/``. Such an entry is never opened, so one crafted
    path cannot hide the rest of the report or disclose a host file's digest.

    ``signature_path`` checks ``MANIFEST.sig`` over the manifest *file bytes*:
    a wrong digest is reported as ``signature invalid`` and keeps ``ok`` false
    even when every artifact matches, so a verified-looking tree cannot be
    re-signed with another key. A signature that is unreadable, not JSON, or
    names an unsupported algorithm is bad input and raises, like the other
    manifest-level defects.
    """

    if expect_tag is not None:
        validate_expected_tag(expect_tag)
    dist = Path(dist)
    manifest_path = Path(manifest_path)
    if not dist.is_dir():
        raise ReleaseError(f"--dist is not a directory: {dist}")
    try:
        raw = manifest_path.read_bytes()
    except FileNotFoundError as exc:
        raise ReleaseError(f"missing: {manifest_path}") from exc
    except OSError as exc:
        raise ReleaseError(f"could not read {manifest_path}: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ReleaseError(f"invalid manifest at {manifest_path}: not UTF-8 ({exc})") from exc
    except json.JSONDecodeError as exc:
        raise ReleaseError(f"invalid manifest JSON at {manifest_path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
        raise ReleaseError(f"invalid manifest: {manifest_path} has no artifacts list")
    version = payload.get("manifest_version")
    if version != MANIFEST_VERSION:
        raise ReleaseError(
            f"unsupported manifest_version at {manifest_path}: "
            f"expected {MANIFEST_VERSION}, found {version!r}"
        )
    sbom = payload.get("sbom")
    if not isinstance(sbom, dict) or not isinstance(sbom.get("sha256"), str):
        raise ReleaseError(f"invalid manifest: {manifest_path} has no sbom digest")
    if sbom.get("path") != SBOM_NAME:
        raise ReleaseError(
            f"invalid manifest: {manifest_path} declares sbom.path "
            f"{sbom.get('path')!r}, expected {SBOM_NAME!r}"
        )

    errors: list[str] = []
    input_errors: list[str] = []
    declared: dict[str, dict[str, Any]] = {}
    artifacts: list[dict[str, Any]] = []
    sbom_missing = False
    for entry in payload["artifacts"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ReleaseError(f"invalid manifest: {manifest_path} has a malformed artifact entry")
        relative = entry["path"]
        declared[relative] = entry
        target = _safe_target(dist, relative)
        if target is None:
            message = f"unsafe path: {relative} (escapes --dist)"
            input_errors.append(message)
            errors.append(message)
            artifacts.append({"path": relative, "sha256": None, "bytes": None, "ok": False})
            continue
        if not target.is_file() or target.is_symlink():
            errors.append(f"missing: {relative}")
            sbom_missing = sbom_missing or relative == SBOM_NAME
            artifacts.append({"path": relative, "sha256": None, "bytes": None, "ok": False})
            continue
        try:
            digest, size = _file_digest(target)
        except OSError as exc:
            errors.append(f"unreadable: {relative} ({exc})")
            artifacts.append({"path": relative, "sha256": None, "bytes": None, "ok": False})
            continue
        entry_errors = []
        if digest != entry.get("sha256"):
            entry_errors.append(
                f"mismatch: {relative} (expected sha256 {entry.get('sha256')}, got {digest})"
            )
        if size != entry.get("bytes"):
            entry_errors.append(
                f"mismatch: {relative} (expected bytes {entry.get('bytes')}, got {size})"
            )
        errors.extend(entry_errors)
        artifacts.append(
            {"path": relative, "sha256": digest, "bytes": size, "ok": not entry_errors}
        )

    sbom_path = dist / SBOM_NAME
    if not sbom_path.is_file() or sbom_path.is_symlink():
        if not sbom_missing:
            errors.append(f"sbom mismatch: {SBOM_NAME} is missing")
    else:
        try:
            actual, _ = _file_digest(sbom_path)
        except OSError as exc:
            errors.append(f"unreadable: {SBOM_NAME} ({exc})")
        else:
            if actual != sbom["sha256"]:
                errors.append(
                    f"sbom mismatch: {SBOM_NAME} (expected sha256 {sbom['sha256']}, got {actual})"
                )

    for path in release_files(dist):
        relative = path.relative_to(dist).as_posix()
        if relative not in declared:
            errors.append(f"undeclared: {relative}")

    versions = payload.get("versions")
    declared_tag = versions.get("tag") if isinstance(versions, dict) else None
    if expect_tag is not None:
        expected = validate_expected_tag(expect_tag)
        if not isinstance(declared_tag, str) or expected != _normalise_tag(declared_tag):
            errors.append(f"tag mismatch: expected {expect_tag}, manifest has {declared_tag}")

    if signature_path is not None:
        errors.extend(_verify_signature(manifest_path, raw, Path(signature_path), key))
    if asymmetric_signature_path is not None:
        if public_key_path is None:
            raise ReleaseError(
                "--sig-asym needs --public-key; an asymmetric signature is checked "
                "against a published key, not the manifest"
            )
        errors.extend(
            _verify_asymmetric_signature(
                raw, Path(asymmetric_signature_path), Path(public_key_path)
            )
        )

    return {
        "ok": not errors,
        "artifacts": artifacts,
        "errors": errors,
        "input_errors": input_errors,
    }

def _verify_signature(
    manifest_path: Path, manifest: bytes, signature_path: Path, key: bytes | None
) -> list[str]:
    """Check ``signature_path`` over ``manifest``; return verdict lines.

    Bad structure raises (:class:`ReleaseError`, exit 2); a digest that simply
    does not match is a verdict (``signature invalid``, exit 1). The key itself
    is never echoed, only the variable name to set.
    """

    try:
        signature_raw = signature_path.read_bytes()
    except FileNotFoundError as exc:
        raise ReleaseError(f"missing: {signature_path}") from exc
    except OSError as exc:
        raise ReleaseError(f"could not read {signature_path}: {exc}") from exc
    try:
        signature = json.loads(signature_raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ReleaseError(f"invalid signature at {signature_path}: not UTF-8 ({exc})") from exc
    except json.JSONDecodeError as exc:
        raise ReleaseError(f"invalid signature JSON at {signature_path}: {exc}") from exc
    if not isinstance(signature, dict):
        raise ReleaseError(f"invalid signature: {signature_path} is not a JSON object")
    if signature.get("algorithm") != SIGNATURE_ALGORITHM:
        raise ReleaseError(
            f"unsupported signature algorithm at {signature_path}: "
            f"expected {SIGNATURE_ALGORITHM}, found {signature.get('algorithm')!r}"
        )
    digest = signature.get("digest")
    if not isinstance(digest, str) or not isinstance(signature.get("key_id"), str):
        raise ReleaseError(f"invalid signature: {signature_path} has no digest and key_id")
    if not _SHA256_DIGEST.match(digest):
        # Validated before the comparison: ``hmac.compare_digest`` raises
        # ``TypeError`` on non-ASCII text, and a malformed signature file is bad
        # input (exit 2), not a crash.
        raise ReleaseError(
            f"invalid signature: {signature_path} digest is not a 64-character "
            "lowercase hex sha256"
        )
    if key is None:
        raise ReleaseError(f"signature verification needs a key ({DEFAULT_KEY_ENV} is not set)")
    expected = hmac.new(key, manifest, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, digest):
        return [f"signature invalid: {signature_path.name} does not sign {manifest_path.name}"]
    return []


def _verify_asymmetric_signature(
    manifest: bytes, signature_path: Path, public_key_path: Path
) -> list[str]:
    """Check the RSA envelope; structural problems are bad input, mismatches are verdicts."""

    from .release_asym import AsymmetricSignatureError, verify_manifest_bytes

    try:
        signature_raw = signature_path.read_bytes()
    except FileNotFoundError as exc:
        raise ReleaseError(f"missing: {signature_path}") from exc
    except OSError as exc:
        raise ReleaseError(f"could not read {signature_path}: {exc}") from exc
    try:
        verify_manifest_bytes(manifest, signature_raw, public_key_path)
    except AsymmetricSignatureError as exc:
        if str(exc).startswith("signature invalid"):
            return [f"asymmetric {exc}"]
        raise ReleaseError(str(exc)) from exc
    return []
