"""#816: the human approval entry point for a shared workspace.

A shared workspace keeps one store per caller (``callers/<id>/janus.db``), so a
pending write approval is visible only inside the store that owns it:
``janus mcp approvals`` opens the store the current token points at. This module
adds the cross-caller view and a decision that is written back into the owning
store, reusing ``ApprovalLedger`` instead of a second approval model.

The list path never calls :func:`open_store`: it reads each file ``mode=ro``
through a two-method adapter, so a caller directory without a database is named
and left without one, and no schema is migrated by a command that only lists.
The decide path opens exactly one store read-write, and records the decision in
that store's audit trail.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .mcp.auth import ApprovalLedger, AuditLedger
from .team import TeamError, list_callers

__all__ = ["DECIDE_TOOL", "PROJECTION_KEYS", "TeamApprovalError", "decide", "list_pending"]

DECIDE_TOOL = "janus_mcp_approval_decide"
PROJECTION_KEYS = ("id", "caller_id", "tool", "argument_hash", "expires_at", "store")


class TeamApprovalError(TeamError):
    """A decision that cannot be honoured, with a code the CLI can branch on."""


class _ReadOnlyStore:
    """The two attributes ``ApprovalLedger`` uses, on a ``mode=ro`` connection.

    No migration, no ``journal_mode``, no file creation: ``open_store`` would
    do all three, and listing cannot. The lock is a no-op because this
    connection has one reader and writes nothing.
    """

    def __init__(self, path: Path) -> None:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        self.connection = sqlite3.connect(uri, uri=True, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row

    @contextmanager
    def locked(self) -> Iterator["_ReadOnlyStore"]:
        yield self

    def close(self) -> None:
        self.connection.close()


def _open_readonly(path: Path) -> Optional[_ReadOnlyStore]:
    """A read-only store, or ``None`` when the file cannot be opened at all.

    ``_ReadOnlyStore`` connects in ``__init__``, so a store left mode ``000``
    raises there — a ``sqlite3.DatabaseError`` outside any query handler. Callers
    name that store and carry on instead of losing the whole listing to it.
    """

    try:
        return _ReadOnlyStore(path)
    except sqlite3.DatabaseError:
        return None


def _check_instant(as_of: Optional[datetime]) -> Optional[datetime]:
    if as_of is not None and (as_of.tzinfo is None or as_of.utcoffset() is None):
        raise TeamApprovalError("timestamp_invalid", "as_of must be timezone-aware")
    return as_of


def _label(home: str | Path, store: str) -> str:
    """The store's location inside the workspace, never the absolute path."""

    try:
        return Path(store).resolve().relative_to(Path(home).resolve()).as_posix()
    except ValueError:
        return f"stores/{Path(store).name}"


def _project(approval: Any, label: str) -> dict[str, Any]:
    return {
        "id": approval.id,
        "caller_id": approval.caller_id,
        "tool": approval.tool,
        "argument_hash": approval.argument_hash,
        "expires_at": approval.expires_at.isoformat(),
        "store": label,
    }


def list_pending(
    home: str | Path, *, as_of: Optional[datetime] = None
) -> tuple[list[dict[str, Any]], list[str]]:
    """Every pending approval in the workspace, plus the stores it could not read.

    ``as_of`` is passed to ``ApprovalLedger.query``, so a decision recorded
    after that instant reads as pending instead of being known early. A caller
    directory with no database is returned as a ``store_missing`` note rather
    than being skipped silently or created, and a file that cannot be read as a
    Janus store is returned as ``store_unreadable``: an unreadable trail is not
    an empty one.
    """

    stamp = _check_instant(as_of)
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    for caller in list_callers(home):
        label = _label(home, caller["store"])
        if not caller["exists"]:
            notes.append(f"store_missing {caller['caller_id']} {label}")
            continue
        store = _open_readonly(Path(caller["store"]))
        if store is None:
            notes.append(f"store_unreadable {caller['caller_id']} {label}")
            continue
        try:
            approvals = ApprovalLedger(store).query(stamp)
        except sqlite3.DatabaseError:
            # A file that is not a migrated Janus store is named, not skipped:
            # a caller whose approvals are unreadable is not a caller with none.
            notes.append(f"store_unreadable {caller['caller_id']} {label}")
            continue
        finally:
            store.close()
        rows.extend(
            _project(approval, label)
            for approval in approvals
            if approval.decision == "pending"
        )
    return rows, notes


def _owner(home: str | Path, approval_id: str) -> tuple[str, str]:
    """Find the caller store that holds ``approval_id``, read-only.

    A store that cannot be read at all is skipped rather than aborting the
    search: the approval being decided may live in a healthy sibling, and
    ``list_pending`` already names the unreadable one.
    """

    for caller in list_callers(home):
        if not caller["exists"]:
            continue
        store = _open_readonly(Path(caller["store"]))
        if store is None:
            continue
        try:
            found = ApprovalLedger(store).get(approval_id)
        except sqlite3.DatabaseError:
            continue
        finally:
            store.close()
        if found is not None:
            return caller["caller_id"], caller["store"]
    raise TeamApprovalError("approval_unknown", f"no caller store holds {approval_id}")


def decide(
    home: str | Path,
    approval_id: str,
    decision: str,
    by: str,
    *,
    allow_self_approval: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Decide one approval in the store that owns it, and audit the decision.

    A caller deciding its own request is refused by default (#735 AC2): ``by``
    equal to the requesting ``caller_id`` means there is no second person, and
    the refusal happens before ``ApprovalLedger.decide`` so the row stays
    pending for someone who can act on it. ``allow_self_approval`` is the
    documented downgrade, and the audit detail names it so the exception is
    visible in the trail rather than implied.
    """

    from .memory.store import open_store

    if decision not in {"approved", "denied"}:
        raise TeamApprovalError("decision_invalid", f"unknown decision {decision!r}")
    stamp = now or datetime.now(timezone.utc)
    caller_id, store_path = _owner(home, approval_id)
    store = open_store(store_path)
    try:
        ledger = ApprovalLedger(store)
        approval = ledger.get(approval_id)
        if approval is None:
            raise TeamApprovalError("approval_unknown", f"no approval {approval_id}")
        if approval.decision != "pending":
            raise TeamApprovalError(
                "approval_decided",
                f"approval {approval_id} is already {approval.decision}",
            )
        override = by == caller_id and allow_self_approval
        if by == caller_id and not allow_self_approval:
            raise TeamApprovalError(
                "self_approval_refused",
                f"approval {approval_id} belongs to caller {caller_id}; "
                "a different caller must decide it, or pass --allow-self-approval",
            )
        decided = ledger.decide(approval_id, decision, by, stamp)
        detail = f"decided by {by}"
        if override:
            detail += " (self_approval_override)"
        AuditLedger(store).append(
            recorded_at=stamp,
            caller_id=by,
            tool=DECIDE_TOOL,
            decision=decision,
            approval_id=approval_id,
            detail=detail,
        )
    finally:
        store.close()
    return {
        **_project(decided, _label(home, store_path)),
        "decision": decided.decision,
        "decided_by": decided.decided_by,
        "decided_at": decided.decided_at.isoformat() if decided.decided_at else None,
    }
