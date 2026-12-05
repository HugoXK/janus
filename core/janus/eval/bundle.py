"""Reproducible research artifact bundles (#141).

A bundle is a directory that contains one verified as-of snapshot, the model
artifact that produced the forecasts, the forecast records, the report, and a
manifest that hashes every byte. Verification recomputes those hashes; it does
not re-run a model, so "reproduce" means the committed numbers are still the
ones that were signed, not that a new fit would produce them.

A missing or stale input is an explicit error. The bundle never invents a
snapshot hash, never writes over a non-empty output directory, and never drops a
forecast stamped after ``as_of``. There is no execution path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from .. import __version__
from ..contracts import SCHEMA_VERSION
from ..memory.snapshot_archive import verify_snapshot

BUNDLE_VERSION = "research-bundle-v1"

REQUIRED_ROLES = frozenset({"snapshot", "model", "report", "forecasts"})


class BundleError(ValueError):
    """Base class for bundle failures."""


class InvalidBundleInput(BundleError):
    """A path, timestamp, forecast, or manifest entry is malformed."""


class BundleExistsError(BundleError):
    """The output directory already holds files."""


class StaleBundleInput(BundleError):
    """An input predates or postdates the bundle's point-in-time cut."""


def _aware(value: Optional[datetime], label: str) -> datetime:
    if value is None or value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise InvalidBundleInput(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_time(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        return _aware(value, label)
    if not isinstance(value, str):
        raise InvalidBundleInput(f"{label} must be an ISO-8601 string")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidBundleInput(f"{label} is not ISO-8601: {value}") from exc
    return _aware(stamp, label)


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str
    ).encode("utf-8")


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _load_json(path: Path, label: str) -> Any:
    if not path.exists():
        raise InvalidBundleInput(f"{label} not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InvalidBundleInput(f"{label} is not valid JSON: {path}: {exc}") from exc


def _relative_ok(name: str) -> bool:
    candidate = Path(name)
    return bool(name) and not candidate.is_absolute() and ".." not in candidate.parts


@dataclass(frozen=True)
class BundleVerification:
    ok: bool
    errors: tuple[str, ...]
    bundle_id: str
    files: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": list(self.errors),
            "bundle_id": self.bundle_id,
            "files": self.files,
        }


@dataclass(frozen=True)
class Bundle:
    path: Path
    bundle_id: str
    as_of: datetime
    code_version: str
    snapshot_hash: str
    model_artifact_id: str
    forecasts: tuple[str, ...]
    files: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": BUNDLE_VERSION,
            "bundle_id": self.bundle_id,
            "as_of": self.as_of.isoformat(),
            "code_version": self.code_version,
            "snapshot_hash": self.snapshot_hash,
            "model_artifact_id": self.model_artifact_id,
            "forecasts": list(self.forecasts),
            "files": list(self.files),
            "manifest": str(self.path / "manifest.json"),
        }


def _validated_forecasts(entries: Any, as_of: datetime) -> list[dict[str, Any]]:
    if not isinstance(entries, list) or not entries:
        raise InvalidBundleInput("forecasts must be a non-empty list")
    seen: set[str] = set()
    forecasts: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise InvalidBundleInput(f"forecast {index} must be an object")
        identifier = entry.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise InvalidBundleInput(f"forecast {index} is missing a string id")
        if identifier in seen:
            raise InvalidBundleInput(f"duplicate forecast id: {identifier}")
        seen.add(identifier)
        if "as_of" not in entry:
            raise InvalidBundleInput(f"forecast {identifier} is missing as_of")
        stamp = _parse_time(entry["as_of"], f"forecast {identifier} as_of")
        if stamp > as_of:
            raise StaleBundleInput(
                f"forecast {identifier} is dated {stamp.isoformat()} after the "
                f"bundle as_of {as_of.isoformat()}"
            )
        probability = entry.get("probability")
        if probability is not None:
            if not isinstance(probability, (int, float)) or isinstance(probability, bool):
                raise InvalidBundleInput(
                    f"forecast {identifier} probability must be a number"
                )
            if not 0.0 <= float(probability) <= 1.0:
                raise InvalidBundleInput(
                    f"forecast {identifier} probability is outside [0, 1]"
                )
        forecasts.append(entry)
    return sorted(forecasts, key=lambda item: str(item["id"]))


def _validated_model(path: Path, as_of: datetime) -> tuple[dict[str, Any], str]:
    payload = _load_json(path, "model artifact")
    if not isinstance(payload, dict):
        raise InvalidBundleInput(f"model artifact must be an object: {path}")
    artifact_id = payload.get("artifact_id")
    if not isinstance(artifact_id, str) or not artifact_id:
        raise InvalidBundleInput(f"model artifact is missing artifact_id: {path}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", artifact_id):
        raise InvalidBundleInput(
            f"model artifact_id is not a safe file name: {artifact_id!r}"
        )
    created = payload.get("created_at")
    if created is not None:
        stamp = _parse_time(created, f"model {artifact_id} created_at")
        if stamp > as_of:
            raise StaleBundleInput(
                f"model {artifact_id} was created after the bundle as_of"
            )
    return payload, artifact_id


def _snapshot_manifest(snapshot_dir: Path, as_of: datetime) -> dict[str, Any]:
    result = verify_snapshot(snapshot_dir)
    if not result.ok:
        raise InvalidBundleInput(
            "snapshot verification failed: " + "; ".join(result.errors)
        )
    manifest = _load_json(snapshot_dir / "manifest.json", "snapshot manifest")
    if not isinstance(manifest, dict):
        raise InvalidBundleInput("snapshot manifest must be an object")
    snapshot_as_of = _parse_time(manifest.get("as_of"), "snapshot as_of")
    if snapshot_as_of != as_of:
        raise StaleBundleInput(
            f"snapshot as_of {snapshot_as_of.isoformat()} does not match the "
            f"bundle as_of {as_of.isoformat()}"
        )
    return manifest


def _copy_snapshot(snapshot_dir: Path, target: Path, manifest: dict[str, Any]) -> None:
    target.mkdir(parents=True, exist_ok=True)
    files = manifest.get("files", {})
    if not isinstance(files, dict) or not files:
        raise InvalidBundleInput("snapshot manifest has no files")
    for name in sorted(files):
        if not _relative_ok(name):
            raise InvalidBundleInput(f"unsafe snapshot entry: {name}")
        source = snapshot_dir / name
        if not source.exists():
            raise InvalidBundleInput(f"snapshot file missing: {name}")
        shutil.copyfile(source, target / name)
    shutil.copyfile(snapshot_dir / "manifest.json", target / "manifest.json")


def _write_json(path: Path, payload: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def _collect_files(root: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative == "manifest.json":
            continue
        entries.append(
            {
                "path": relative,
                "sha256": _digest(path),
                "bytes": path.stat().st_size,
            }
        )
    return entries


def create_bundle(
    out: Path,
    *,
    as_of: datetime,
    code_version: str,
    snapshot_dir: Path,
    model_path: Path,
    report_path: Path,
    forecasts: Sequence[dict[str, Any]],
    commands: Iterable[str] = (),
    notes: str = "",
) -> Bundle:
    """Write a self-contained, hash-manifested research bundle.

    ``out`` must not already hold files. Every input is validated before the
    first byte is written, so a bad forecast or a stale snapshot leaves nothing
    half-created.
    """

    stamp = _aware(as_of, "as_of")
    if not code_version or not isinstance(code_version, str):
        raise InvalidBundleInput("code_version must be a non-empty string")
    target = Path(out)
    if target.exists() and not target.is_dir():
        # `iterdir()` on a regular file raises NotADirectoryError, which is not a
        # BundleError: the CLI would print a traceback instead of the documented
        # "must be empty or absent" failure.
        raise BundleExistsError(
            f"output path is not a directory: {target}; choose a new path"
        )
    if target.exists() and any(target.iterdir()):
        raise BundleExistsError(
            f"output directory is not empty: {target}; choose a new path"
        )

    snapshot_manifest = _snapshot_manifest(Path(snapshot_dir), stamp)
    model, artifact_id = _validated_model(Path(model_path), stamp)
    report = _load_json(Path(report_path), "report")
    if not isinstance(report, (dict, list)):
        raise InvalidBundleInput("report must be a JSON object or list")
    ordered_forecasts = _validated_forecasts(list(forecasts), stamp)
    command_list = [str(command) for command in commands]
    if any(not command.strip() for command in command_list):
        raise InvalidBundleInput("commands must not be blank")

    target.mkdir(parents=True, exist_ok=True)
    _copy_snapshot(Path(snapshot_dir), target / "snapshot", snapshot_manifest)

    models_dir = target / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    model_name = f"{artifact_id}.json"
    shutil.copyfile(model_path, models_dir / model_name)

    shutil.copyfile(report_path, target / "report.json")
    _write_json(target / "forecasts.json", ordered_forecasts)

    files = _collect_files(target)
    roles = {entry["path"]: "snapshot" for entry in files if entry["path"].startswith("snapshot/")}
    roles[f"models/{model_name}"] = "model"
    roles["report.json"] = "report"
    roles["forecasts.json"] = "forecasts"
    for entry in files:
        entry["role"] = roles.get(entry["path"], "support")

    content: dict[str, Any] = {
        "bundle_version": BUNDLE_VERSION,
        "as_of": stamp.isoformat(),
        "code_version": code_version,
        "janus_version": __version__,
        "schema_version": SCHEMA_VERSION,
        "snapshot": {
            "snapshot_hash": snapshot_manifest.get("snapshot_hash", ""),
            "archive_version": snapshot_manifest.get("archive_version", ""),
            "as_of": snapshot_manifest.get("as_of", ""),
            "counts": snapshot_manifest.get("counts", {}),
        },
        "model": {
            "artifact_id": artifact_id,
            "file": f"models/{model_name}",
            "created_at": model.get("created_at"),
        },
        "report": {"file": "report.json"},
        "forecasts": {
            "file": "forecasts.json",
            "ids": [str(entry["id"]) for entry in ordered_forecasts],
        },
        "commands": command_list,
        "notes": notes,
        "files": files,
        "instructions": [
            "verify the bundle: janus bundle verify <bundle-dir>",
            "the snapshot is self-contained under snapshot/ and verifies with "
            "janus archive verify snapshot",
            "re-run the commands below at the recorded as_of; the hashes in "
            "this manifest are the numbers the run is allowed to reproduce",
        ],
        "limitations": [
            "verification checks byte-level identity, not that a refit would "
            "produce the same numbers",
            "a bundle is research tooling, not investment advice and not an "
            "execution path",
        ],
    }
    bundle_id = hashlib.sha256(_canonical(content)).hexdigest()
    manifest = {**content, "bundle_id": bundle_id}
    _write_json(target / "manifest.json", manifest)
    return Bundle(
        path=target,
        bundle_id=bundle_id,
        as_of=stamp,
        code_version=code_version,
        snapshot_hash=str(content["snapshot"]["snapshot_hash"]),
        model_artifact_id=artifact_id,
        forecasts=tuple(content["forecasts"]["ids"]),
        files=tuple(files),
    )


def verify_bundle(path: Path) -> BundleVerification:
    """Recompute every hash and check the snapshot and bundle ids."""

    target = Path(path)
    manifest_path = target / "manifest.json"
    if not manifest_path.exists():
        return BundleVerification(False, ("missing manifest.json",), "")
    # exists() is true for a directory and for a FIFO: reading either raises an
    # OSError or blocks inside open(), so answer with a verdict instead.
    if not manifest_path.is_file():
        return BundleVerification(False, ("manifest.json is not a file",), "")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return BundleVerification(False, (f"invalid manifest: {exc}",), "")
    if not isinstance(manifest, dict):
        return BundleVerification(False, ("manifest must be an object",), "")
    errors: list[str] = []
    root = target.resolve()
    if manifest.get("bundle_version") != BUNDLE_VERSION:
        errors.append(
            f"unsupported bundle_version: {manifest.get('bundle_version')!r}"
        )
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        errors.append("manifest files must be a non-empty list")
        files = []
    seen: set[str] = set()
    roles: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            errors.append("manifest file entry must be an object")
            continue
        name = str(entry.get("path", ""))
        if not _relative_ok(name):
            errors.append(f"unsafe path in manifest: {name!r}")
            continue
        if name in seen:
            errors.append(f"duplicate path in manifest: {name}")
            continue
        seen.add(name)
        candidate = target / name
        if candidate.is_symlink():
            errors.append(
                f"symlinked entry in manifest: {name} -> {os.readlink(candidate)}"
            )
            continue
        resolved = candidate.resolve()
        if resolved != root and root not in resolved.parents:
            errors.append(f"entry escapes bundle: {name}")
            continue
        if not candidate.exists():
            errors.append(f"missing file: {name}")
            continue
        if not candidate.is_file():
            errors.append(f"entry is not a file: {name}")
            continue
        roles.add(str(entry.get("role", "")))
        if _digest(candidate) != entry.get("sha256"):
            errors.append(f"hash mismatch: {name}")
        if candidate.stat().st_size != entry.get("bytes"):
            errors.append(f"size mismatch: {name}")
    missing_roles = REQUIRED_ROLES - roles
    if missing_roles:
        errors.append("manifest missing roles: " + ", ".join(sorted(missing_roles)))

    # The manifest claims to hash every byte of the bundle, so walk the directory
    # too: a file added after creation is otherwise invisible to verification and
    # a reviewer would read an injected sidecar as part of the signed bundle.
    for path in sorted(target.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(target).as_posix()
        if relative == "manifest.json" or relative in seen:
            continue
        errors.append(f"undeclared file: {relative}")

    snapshot_dir = target / "snapshot"
    snapshot_result = verify_snapshot(snapshot_dir)
    if not snapshot_result.ok:
        errors.extend(f"snapshot: {error}" for error in snapshot_result.errors)
    snapshot = manifest.get("snapshot")
    if not isinstance(snapshot, dict):
        errors.append("manifest snapshot must be an object")
    elif snapshot.get("snapshot_hash") != snapshot_result.snapshot_hash:
        errors.append("snapshot hash does not match the embedded snapshot")

    for name, expected in (("report.json", "report"), ("forecasts.json", "forecasts")):
        candidate = target / name
        # The entry loop above already reported a non-regular name; opening it
        # here would raise an OSError (directory) or block inside open() (FIFO)
        # instead of returning a verdict. is_file() is False for both and
        # follows symlinks, so the symlink test stays explicit.
        if not candidate.is_file() or candidate.is_symlink():
            continue
        try:
            json.loads(candidate.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"{expected} is not valid JSON: {exc}")

    content = {key: value for key, value in manifest.items() if key != "bundle_id"}
    expected_id = hashlib.sha256(_canonical(content)).hexdigest()
    if expected_id != manifest.get("bundle_id"):
        errors.append("bundle id mismatch")
    return BundleVerification(
        ok=not errors,
        errors=tuple(errors),
        bundle_id=str(manifest.get("bundle_id", "")),
        files=len(files),
    )
