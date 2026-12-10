"""Team tenancy and workspace inspection (#735).

Janus stays local-first: the default install is one person and one store. This
module adds the *file* half of a shared workspace, not an identity provider.

* A workspace is a directory with a ``workspace.json`` marker. It names no
  hosted service and holds no token: the operator still supplies each caller's
  token through ``JANUS_MCP_TOKENS``.
* Each caller owns ``<home>/callers/<id>/janus.db`` (the rule in
  :mod:`janus.mcp.tenancy`), a file that is created when the store is first
  opened. Two callers share the workspace directory, never a token and never a
  database file; ``verify`` compares store identity by device/inode, so a
  hardlink counts as sharing.
The module is deliberately read-mostly. ``add_caller`` creates the same caller
directory the MCP wiring would create and ``verify`` only reads.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional
from uuid import uuid4

from .mcp.tenancy import (
    CALLERS_DIRNAME,
    METADATA_NAME,
    STORE_NAME,
    caller_store_path,
    store_digest,
)

__all__ = [
    "TEAM_SPEC_VERSION",
    "TeamError",
    "add_caller",
    "init_workspace",
    "list_callers",
    "load_workspace",
    "verify_workspace",
    "write_json",
]

TEAM_SPEC_VERSION = "janus-team/1"
WORKSPACE_NAME = "workspace.json"


class TeamError(ValueError):
    """A workspace document that cannot be honoured."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


def _iso(value: Optional[datetime] = None) -> str:
    moment = value or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise TeamError("timestamp_invalid", "timestamp must be timezone-aware")
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _workspace_path(home: str | Path) -> Path:
    return Path(home).expanduser() / WORKSPACE_NAME


def _workspace_directory(home: str | Path) -> Path:
    directory = Path(home).expanduser()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise TeamError(
            "workspace_unwritable", f"cannot create workspace {directory}: {exc}"
        ) from exc
    return directory


def load_workspace(home: str | Path) -> dict[str, Any]:
    """Read the workspace marker, refusing anything that is not one.

    A missing marker is ``workspace_missing`` rather than an implicit create:
    reading a directory that was never initialised must not look like an empty
    workspace with zero callers.
    """

    path = _workspace_path(home)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise TeamError(
            "workspace_missing",
            f"{path} does not exist; run 'janus team init --home {Path(home)}' first",
        ) from exc
    except OSError as exc:
        raise TeamError("workspace_invalid", f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise TeamError("workspace_invalid", f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise TeamError("workspace_invalid", f"{path} must hold a JSON object")
    if payload.get("spec_version") != TEAM_SPEC_VERSION:
        raise TeamError(
            "workspace_invalid",
            f"{path} spec_version is {payload.get('spec_version')!r}; "
            f"expected {TEAM_SPEC_VERSION!r}",
        )
    for field in ("workspace_id", "created_at"):
        if not isinstance(payload.get(field), str) or not payload[field]:
            raise TeamError("workspace_invalid", f"{path} has no {field}")
    return payload


def _atomic_write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return path


def write_json(path: str | Path, payload: Mapping[str, Any]) -> Path:
    """Write canonical, stable JSON with owner-only permissions."""

    body = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    try:
        return _atomic_write(Path(path).expanduser(), body)
    except OSError as exc:
        raise TeamError("output_unwritable", f"cannot write {path}: {exc}") from exc


def init_workspace(
    home: str | Path,
    *,
    name: str = "",
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Create the workspace marker once; a second call returns it unchanged."""

    directory = _workspace_directory(home)
    path = directory / WORKSPACE_NAME
    if path.exists():
        return load_workspace(directory)
    payload = {
        "spec_version": TEAM_SPEC_VERSION,
        "workspace_id": uuid4().hex,
        "name": name.strip() or directory.name,
        "created_at": _iso(now),
    }
    write_json(path, payload)
    return payload


def add_caller(
    home: str | Path,
    caller_id: str,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Create one caller directory; refuse a collision instead of sharing a store."""

    init_workspace(home, now=now)
    try:
        store = caller_store_path(home, caller_id)
    except Exception as exc:  # TenancyError carries its own code
        code = getattr(exc, "code", "caller_invalid")
        raise TeamError(code, str(exc)) from exc
    return {
        "caller_id": caller_id,
        "store": str(store),
        "store_sha256": store_digest(store),
        "exists": store.exists(),
    }


def list_callers(home: str | Path) -> list[dict[str, Any]]:
    """List the caller directories, naming a malformed one instead of skipping it."""

    load_workspace(home)
    directory = Path(home).expanduser() / CALLERS_DIRNAME
    if not directory.exists():
        return []
    rows: list[dict[str, Any]] = []
    for child in sorted(directory.iterdir(), key=lambda item: item.name):
        if not child.is_dir():
            continue
        metadata = child / METADATA_NAME
        try:
            recorded = json.loads(metadata.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise TeamError(
                "caller_metadata_invalid",
                f"caller directory {child.name!r} has no {METADATA_NAME}",
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise TeamError(
                "caller_metadata_invalid",
                f"caller directory {child.name!r}: cannot read {METADATA_NAME}: {exc}",
            ) from exc
        caller_id = recorded.get("caller_id") if isinstance(recorded, Mapping) else None
        if not isinstance(caller_id, str) or not caller_id:
            raise TeamError(
                "caller_metadata_invalid",
                f"caller directory {child.name!r} has no caller_id",
            )
        # The directory name is the slug of the id, so a metadata edit must not
        # turn one directory into a second name for another caller (review F1).
        if caller_id.lower() != child.name:
            raise TeamError(
                "caller_metadata_invalid",
                f"caller directory {child.name!r} records caller_id {caller_id!r}",
            )
        store = child / STORE_NAME
        rows.append(
            {
                "caller_id": caller_id,
                "store": str(store),
                "store_sha256": store_digest(store),
                "exists": store.exists(),
            }
        )
    return rows


def verify_workspace(home: str | Path) -> dict[str, Any]:
    """Read-only invariants for a shared workspace.

    The important one is negative: no caller's store may be the shared
    ``<home>/janus.db`` or another caller's store. Identity is the file itself,
    not one of its names: when the store exists it is compared by device/inode,
    so a hardlink is caught as well as a symlink (#735 review B1). A store that
    does not exist yet is compared by resolved path.

    A workspace that passes this check has per-caller storage. It says nothing
    about where outside the workspace a caller keeps its own file, and nothing
    about the permissions of a workspace directory that already existed before
    ``init`` (owner-only modes are applied only when this module creates one).
    """

    workspace = load_workspace(home)
    callers = list_callers(home)
    problems: list[str] = []
    shared = os.path.realpath(str(Path(home).expanduser() / "janus.db"))
    shared_identity: Optional[tuple[int, int]] = None
    try:
        shared_stat = os.stat(shared)
    except OSError:
        shared_stat = None
    if shared_stat is not None:
        shared_identity = (shared_stat.st_dev, shared_stat.st_ino)
    seen: dict[object, str] = {}
    for row in callers:
        resolved = os.path.realpath(row["store"])
        try:
            stats = os.stat(row["store"])
        except OSError:
            stats = None
        identity: object = (
            (stats.st_dev, stats.st_ino) if stats is not None else resolved
        )
        if resolved == shared or identity == shared_identity:
            problems.append(
                f"caller {row['caller_id']!r} resolves to the shared store {shared}"
            )
        first = seen.setdefault(identity, row["caller_id"])
        if first != row["caller_id"]:
            problems.append(
                f"callers {first!r} and {row['caller_id']!r} share the store {resolved}"
            )
    return {
        "ok": not problems,
        "workspace": workspace,
        "callers": callers,
        "problems": problems,
    }
