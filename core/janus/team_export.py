"""Deterministic, read-only audit export across a workspace (#818).

Each caller owns a store, so the MCP audit trail is split across files. This
module projects every ``mcp_audit`` row into one document, deterministically,
and names what is missing instead of hiding it.

It never opens a store through :func:`janus.memory.store.open_store` — that
would create the file, migrate the schema and write. It reads ``mode=ro``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from .team import TeamError, list_callers, load_workspace, write_json

__all__ = [
    "AUDIT_SPEC_VERSION",
    "NO_AUDIT_TABLE",
    "STORE_UNREADABLE",
    "export_audit",
]

AUDIT_SPEC_VERSION = "janus-team-audit/1"
NO_AUDIT_TABLE = "no_audit_table"
STORE_UNREADABLE = "store_unreadable"


def _iso(stamp: Optional[datetime]) -> Optional[str]:
    if stamp is None:
        return None
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise TeamError("timestamp_invalid", "as_of must be timezone-aware")
    return (
        stamp.astimezone(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _parse(value: str) -> datetime:
    """Parse a stored timestamp; an offset-less one is read as UTC."""

    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _project(
    store: Path, as_of: Optional[datetime], label: str
) -> tuple[list[dict], int, str]:
    """Return ``(rows, pruned_total, status)`` for one caller store."""

    uri = f"file:{quote(str(store), safe='/')}?mode=ro"
    try:
        store.stat()
    except FileNotFoundError:
        return [], 0, NO_AUDIT_TABLE
    except OSError:
        # Path.exists() swallows an unreachable parent's stat refusal on some
        # Python versions, so it cannot tell absent from unreadable (#842).
        return [], 0, STORE_UNREADABLE
    try:
        connection = sqlite3.connect(uri, uri=True)
    except (sqlite3.DatabaseError, OSError):
        # A caller store the export cannot open is a trail it cannot read. It
        # must be named like an absent one, not abort every other caller's
        # rows (#842).
        return [], 0, STORE_UNREADABLE
    connection.row_factory = sqlite3.Row
    try:
        if (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'mcp_audit'"
            ).fetchone()
            is None
        ):
            return [], 0, NO_AUDIT_TABLE
        try:
            row = connection.execute(
                "SELECT value FROM mcp_audit_meta WHERE key = 'pruned_total'"
            ).fetchone()
            pruned = int(row[0]) if row is not None else 0
        except sqlite3.OperationalError:
            pruned = 0
        selected = connection.execute(
            "SELECT seq, recorded_at, caller_id, tool, argument_hash, "
            "approval_id, decision FROM mcp_audit ORDER BY recorded_at, seq"
        ).fetchall()
    except (sqlite3.DatabaseError, OSError):
        # A permission refusal shows up at stat or connect; a file that is not
        # SQLite opens and fails at the first read. Both are the same fact.
        return [], 0, STORE_UNREADABLE
    finally:
        connection.close()
    rows = [
        {
            "caller_id": row["caller_id"],
            "tool": row["tool"],
            "argument_hash": row["argument_hash"],
            "approval_id": row["approval_id"],
            "decision": row["decision"],
            "recorded_at": row["recorded_at"],
            "store": label,
            "seq": int(row["seq"]),
        }
        for row in selected
        if as_of is None or _parse(row["recorded_at"]) <= as_of
    ]
    return rows, pruned, "ok"


def _label(home: Path, store: Path) -> str:
    """The store's location *inside* the workspace, never the absolute path.

    An export is meant to be shared with a reviewer; carrying ``/home/...`` in
    every row would disclose the operator's filesystem layout for a join key
    that ``caller_id`` already provides (#818 review F2).
    """

    try:
        return store.resolve().relative_to(home.resolve()).as_posix()
    except ValueError:
        return f"stores/{store.name}"


def export_audit(
    home: str | Path,
    *,
    out: Optional[str | Path] = None,
    as_of: Optional[datetime] = None,
) -> dict[str, Any]:
    """Project every caller store's ``mcp_audit`` into one deterministic document.

    ``incomplete`` is true when a caller's store or ``mcp_audit`` table is
    absent, when a store cannot be read, *or* when any store reports pruned
    rows. A missing caller is not a smaller trail, it is a trail that is not on
    disk, so it must never read as complete (#818 review B1); an unreadable
    store is the same class of fact (#842). ``pruned_total`` is the store's current counter,
    not a value reconstructed at ``as_of``; an ``--as-of`` export therefore
    over-reports pruning rather than under-reports it (#818 review B2).
    """

    workspace = load_workspace(home)
    directory = Path(home)
    rows: list[dict[str, Any]] = []
    stores: list[dict[str, Any]] = []
    pruned_total = 0
    missing_stores = 0
    unreadable_stores = 0
    for caller in list_callers(home):
        store = Path(caller["store"])
        label = _label(directory, store)
        projected, pruned, status = _project(store, as_of, label)
        pruned_total += pruned
        if status == NO_AUDIT_TABLE:
            missing_stores += 1
        elif status == STORE_UNREADABLE:
            unreadable_stores += 1
        rows.extend(projected)
        stores.append(
            {
                "caller_id": caller["caller_id"],
                "store": label,
                "status": status,
                "rows": len(projected),
                "pruned_total": pruned,
            }
        )
    rows.sort(
        key=lambda item: (
            item["caller_id"],
            _parse(item["recorded_at"]),
            item["recorded_at"],
            item["seq"],
        )
    )
    manifest = {
        "spec_version": AUDIT_SPEC_VERSION,
        "workspace_id": workspace["workspace_id"],
        "as_of": _iso(as_of),
        "incomplete": pruned_total > 0
        or missing_stores > 0
        or unreadable_stores > 0,
        "missing_stores": missing_stores,
        "unreadable_stores": unreadable_stores,
        "pruned_total": pruned_total,
        "stores": stores,
        "rows": rows,
    }
    if out is not None:
        write_json(out, manifest)
    return manifest
