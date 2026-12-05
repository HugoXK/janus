"""Append-only collaborative annotations and review threads.

A thread attaches discussion to a stored research object (a claim, a forecast,
or a thesis). Comments are immutable rows: there is no update or delete API, and
database triggers reject both. Resolving a thread records the actor, the decision
and the decision time; a resolved thread stays open for later comments, which do
not move ``resolved_at``.

Every write also appends an entry to :mod:`janus.memory.audit`, so a resolved
thread is part of the same tamper-evident chain as predictions and outcomes.
Reads are point-in-time: ``threads_as_of`` hides comments created after ``as_of``
and reports a thread resolved after ``as_of`` as still unresolved.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Optional

from .audit import AuditChain, AuditError
from .store import JanusStore

THREAD_REF_KINDS = ("claim", "forecast", "thesis")


class ThreadError(Exception):
    """Base class for thread failures."""


class ThreadReferenceError(ThreadError, ValueError):
    """A thread names an unknown ``ref_kind`` or a reference that does not exist."""


class ThreadAlreadyResolvedError(AuditError):
    """Resolving an already resolved thread would rewrite its decision."""

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        super().__init__(f"thread {thread_id} is already resolved")


def _require_aware(value: datetime, name: str = "as_of") -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _digest(*parts: object) -> str:
    material = "\x1f".join(str(part) for part in parts)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Comment:
    thread_id: str
    author: str
    body: str
    created_at: datetime
    ref_kind: str
    ref_id: str
    id: str = ""

    def __post_init__(self) -> None:
        if not str(self.author).strip():
            raise ValueError("author is required")
        if not str(self.body).strip():
            raise ValueError("comment body is required")
        object.__setattr__(self, "created_at", _require_aware(self.created_at, "created_at"))

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "thread_id": self.thread_id,
            "author": self.author,
            "body": self.body,
            "created_at": self.created_at.isoformat(),
            "ref_kind": self.ref_kind,
            "ref_id": self.ref_id,
        }


@dataclass(frozen=True)
class Thread:
    thread_id: str
    ref_kind: str
    ref_id: str
    created_at: datetime
    resolved_at: Optional[datetime] = None
    resolved_by: Optional[str] = None
    decision: Optional[str] = None

    def __post_init__(self) -> None:
        if self.ref_kind not in THREAD_REF_KINDS:
            raise ThreadReferenceError(
                f"unknown ref_kind {self.ref_kind!r}; expected one of "
                f"{', '.join(THREAD_REF_KINDS)}"
            )
        object.__setattr__(self, "created_at", _require_aware(self.created_at, "created_at"))
        if self.resolved_at is not None:
            object.__setattr__(
                self, "resolved_at", _require_aware(self.resolved_at, "resolved_at")
            )

    def as_dict(self) -> dict[str, object]:
        return {
            "thread_id": self.thread_id,
            "ref_kind": self.ref_kind,
            "ref_id": self.ref_id,
            "created_at": self.created_at.isoformat(),
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "resolved_by": self.resolved_by,
            "decision": self.decision,
        }


@dataclass(frozen=True)
class ThreadView:
    thread_id: str
    ref_kind: str
    ref_id: str
    created_at: datetime
    resolved_at: Optional[datetime]
    resolved_by: Optional[str]
    decision: Optional[str]
    comments: tuple[Comment, ...]

    def as_dict(self) -> dict[str, object]:
        payload = Thread(
            thread_id=self.thread_id,
            ref_kind=self.ref_kind,
            ref_id=self.ref_id,
            created_at=self.created_at,
            resolved_at=self.resolved_at,
            resolved_by=self.resolved_by,
            decision=self.decision,
        ).as_dict()
        payload["comments"] = [comment.as_dict() for comment in self.comments]
        return payload


@contextmanager
def _transaction(store: JanusStore) -> Iterator[None]:
    """Run one logical write atomically, joining a caller's transaction."""

    connection = store.connection
    with store.locked():
        started = not connection.in_transaction
        if started:
            connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if started:
                connection.rollback()
            raise
        else:
            if started:
                connection.commit()


def _reference_exists(store: JanusStore, ref_kind: str, ref_id: str) -> bool:
    if ref_kind == "thesis":
        return store.get_thesis(ref_id) is not None
    if ref_kind == "forecast":
        return store.get_prediction(ref_id) is not None
    if ref_kind == "claim":
        # The repository has no standalone claim table yet, so a claim reference
        # resolves against either persistent research object that carries it.
        return (
            store.get_thesis(ref_id) is not None
            or store.get_prediction(ref_id) is not None
        )
    raise ThreadReferenceError(
        f"unknown ref_kind {ref_kind!r}; expected one of {', '.join(THREAD_REF_KINDS)}"
    )


def _require_reference(store: JanusStore, ref_kind: str, ref_id: str) -> None:
    if not str(ref_id).strip():
        raise ThreadReferenceError(f"ref_id is required for ref_kind {ref_kind!r}")
    if not _reference_exists(store, ref_kind, ref_id):
        raise ThreadReferenceError(
            f"reference {ref_kind} {ref_id!r} not found"
        )


def _row_to_thread(row) -> Thread:
    return Thread(
        thread_id=row["thread_id"],
        ref_kind=row["ref_kind"],
        ref_id=row["ref_id"],
        created_at=datetime.fromisoformat(row["created_at"]),
        resolved_at=(
            datetime.fromisoformat(row["resolved_at"]) if row["resolved_at"] else None
        ),
        resolved_by=row["resolved_by"],
        decision=row["decision"],
    )


def _row_to_comment(row) -> Comment:
    return Comment(
        thread_id=row["thread_id"],
        author=row["author"],
        body=row["body"],
        created_at=datetime.fromisoformat(row["created_at"]),
        ref_kind=row["ref_kind"],
        ref_id=row["ref_id"],
        id=row["id"],
    )


def get_thread(store: JanusStore, thread_id: str) -> Optional[Thread]:
    row = store.connection.execute(
        "SELECT * FROM threads WHERE thread_id = ?", (thread_id,)
    ).fetchone()
    return _row_to_thread(row) if row is not None else None


def _open_thread_in_transaction(
    store: JanusStore, thread_id: str, ref_kind: str, ref_id: str, created_at: datetime
) -> Thread:
    _require_reference(store, ref_kind, ref_id)
    thread = Thread(
        thread_id=thread_id,
        ref_kind=ref_kind,
        ref_id=ref_id,
        created_at=created_at,
    )
    store.connection.execute(
        "INSERT INTO threads(thread_id, ref_kind, ref_id, created_at) VALUES (?, ?, ?, ?)",
        (thread.thread_id, thread.ref_kind, thread.ref_id, thread.created_at.isoformat()),
    )
    AuditChain(store).append(
        "thread",
        thread.thread_id,
        {
            "action": "open",
            "thread_id": thread.thread_id,
            "ref_kind": thread.ref_kind,
            "ref_id": thread.ref_id,
            "created_at": thread.created_at.isoformat(),
        },
        recorded_at=thread.created_at,
        commit=False,
    )
    return thread


def open_thread(
    store: JanusStore,
    ref_kind: str = "",
    ref_id: str = "",
    created_at: Optional[datetime] = None,
    thread_id: Optional[str] = None,
) -> Thread:
    """Create a thread, or return the existing one with the same id.

    The id is derived from ``(ref_kind, ref_id, created_at)`` when the caller
    does not supply one, so replaying the same open call is deterministic.
    """

    if created_at is None:
        raise ValueError("created_at must be timezone-aware")
    stamp = _require_aware(created_at, "created_at")
    if ref_kind not in THREAD_REF_KINDS:
        raise ThreadReferenceError(
            f"unknown ref_kind {ref_kind!r}; expected one of "
            f"{', '.join(THREAD_REF_KINDS)}"
        )
    identifier = thread_id or "thread-" + _digest(ref_kind, ref_id, stamp.isoformat())
    existing = get_thread(store, identifier)
    if existing is not None:
        if existing.ref_kind != ref_kind or existing.ref_id != ref_id:
            raise ThreadReferenceError(
                f"thread {identifier!r} already belongs to {existing.ref_kind} "
                f"{existing.ref_id!r}"
            )
        return existing
    with _transaction(store):
        return _open_thread_in_transaction(store, identifier, ref_kind, ref_id, stamp)


def append_comment(
    store: JanusStore,
    thread_id: Optional[str] = None,
    author: str = "",
    body: str = "",
    created_at: Optional[datetime] = None,
    *,
    ref_kind: str = "",
    ref_id: str = "",
) -> Comment:
    """Append one immutable comment and audit it.

    If ``thread_id`` is omitted, the thread id is derived from the reference and
    the comment time. If the named thread does not exist, it is opened in the
    same transaction, so a failed append cannot leave an empty thread behind.
    """

    if created_at is None:
        raise ValueError("created_at must be timezone-aware")
    stamp = _require_aware(created_at, "created_at")
    if not str(body).strip():
        raise ValueError("comment body is required")
    if not str(author).strip():
        raise ValueError("author is required")
    if ref_kind not in THREAD_REF_KINDS:
        raise ThreadReferenceError(
            f"unknown ref_kind {ref_kind!r}; expected one of "
            f"{', '.join(THREAD_REF_KINDS)}"
        )
    identifier = thread_id or "thread-" + _digest(
        ref_kind, ref_id, stamp.isoformat()
    )

    with _transaction(store):
        thread = get_thread(store, identifier)
        if thread is None:
            if not ref_kind or not ref_id:
                raise ThreadReferenceError(
                    "ref_kind and ref_id are required when opening a thread"
                )
            thread = _open_thread_in_transaction(
                store, identifier, ref_kind, ref_id, stamp
            )
        else:
            ref_kind = ref_kind or thread.ref_kind
            ref_id = ref_id or thread.ref_id
            if thread.ref_kind != ref_kind or thread.ref_id != ref_id:
                raise ThreadReferenceError(
                    f"thread {identifier!r} belongs to {thread.ref_kind} "
                    f"{thread.ref_id!r}, not {ref_kind} {ref_id!r}"
                )
            if stamp < thread.created_at:
                raise ThreadError(
                    f"comment created_at {stamp.isoformat()} predates thread "
                    f"{thread.thread_id} created_at {thread.created_at.isoformat()}"
                )

        ordinal = store.connection.execute(
            "SELECT COUNT(*) FROM comments WHERE thread_id = ?", (identifier,)
        ).fetchone()[0]
        comment_id = "comment-" + _digest(
            identifier, ordinal + 1, author, body, stamp.isoformat()
        )
        comment = Comment(
            thread_id=identifier,
            author=author,
            body=body,
            created_at=stamp,
            ref_kind=ref_kind,
            ref_id=ref_id,
            id=comment_id,
        )
        store.connection.execute(
            "INSERT INTO comments(id, thread_id, author, body, created_at, ref_kind, ref_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                comment.id,
                comment.thread_id,
                comment.author,
                comment.body,
                comment.created_at.isoformat(),
                comment.ref_kind,
                comment.ref_id,
            ),
        )
        AuditChain(store).append(
            "comment",
            comment.id,
            {
                "comment_id": comment.id,
                "thread_id": comment.thread_id,
                "author": comment.author,
                "body": comment.body,
                "created_at": comment.created_at.isoformat(),
                "ref_kind": comment.ref_kind,
                "ref_id": comment.ref_id,
            },
            recorded_at=comment.created_at,
            commit=False,
        )
    return comment


def _latest_comment_at(store: JanusStore, thread_id: str) -> Optional[datetime]:
    row = store.connection.execute(
        "SELECT created_at FROM comments WHERE thread_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (thread_id,),
    ).fetchone()
    return datetime.fromisoformat(row["created_at"]) if row is not None else None


def resolve_thread(
    store: JanusStore,
    thread_id: str,
    actor: str = "",
    decision: str = "",
    resolved_at: Optional[datetime] = None,
) -> Thread:
    """Resolve a thread exactly once, recording actor, decision and time.

    ``resolved_at`` defaults to the latest known timestamp for the thread (its
    creation or newest comment), never to the wall clock. Passing it explicitly
    is the way to pin a decision to an as-of boundary.
    """

    if not str(actor).strip():
        raise ValueError("actor is required")
    if not str(decision).strip():
        raise ValueError("decision is required")
    thread = get_thread(store, thread_id)
    if thread is None:
        raise ThreadReferenceError(f"unknown thread_id {thread_id!r}")
    if thread.resolved_at is not None:
        raise ThreadAlreadyResolvedError(thread_id)

    stamp = resolved_at
    if stamp is None:
        latest = _latest_comment_at(store, thread_id)
        stamp = max(thread.created_at, latest) if latest is not None else thread.created_at
    stamp = _require_aware(stamp, "resolved_at")
    if stamp < thread.created_at:
        raise ThreadError(
            f"resolved_at {stamp.isoformat()} predates thread "
            f"{thread.thread_id} created_at {thread.created_at.isoformat()}"
        )

    with _transaction(store):
        updated = store.connection.execute(
            "UPDATE threads SET resolved_at = ?, resolved_by = ?, decision = ? "
            "WHERE thread_id = ? AND resolved_at IS NULL",
            (stamp.isoformat(), actor, decision, thread_id),
        )
        if updated.rowcount != 1:
            raise ThreadAlreadyResolvedError(thread_id)
        AuditChain(store).append(
            "thread",
            thread_id,
            {
                "action": "resolve",
                "thread_id": thread_id,
                "actor": actor,
                "decision": decision,
                "resolved_at": stamp.isoformat(),
                "ref_kind": thread.ref_kind,
                "ref_id": thread.ref_id,
            },
            recorded_at=stamp,
            commit=False,
        )
    resolved = get_thread(store, thread_id)
    if resolved is None:  # pragma: no cover - the row was written just above
        raise RuntimeError(f"thread {thread_id} vanished after it was recorded")
    return resolved


def threads_as_of(
    store: JanusStore, ref_id: str = "", as_of: Optional[datetime] = None
) -> list[ThreadView]:
    """Return threads for ``ref_id`` as they looked at ``as_of``.

    Comments created after the boundary are absent, and a thread whose
    ``resolved_at`` is after the boundary is reported as unresolved. Ordering is
    ``(created_at, thread_id)`` for threads and ``(created_at, id)`` for
    comments, so the same store and boundary render identically on a rerun.
    """

    if as_of is None:
        raise ValueError("as_of must be timezone-aware")
    if not str(ref_id).strip():
        raise ThreadReferenceError("ref_id is required")
    clock = _require_aware(as_of)
    rows = store.connection.execute(
        "SELECT * FROM threads WHERE ref_id = ? AND created_at <= ? "
        "ORDER BY created_at, thread_id",
        (ref_id, clock.isoformat()),
    ).fetchall()
    views: list[ThreadView] = []
    for row in rows:
        thread = _row_to_thread(row)
        comment_rows = store.connection.execute(
            "SELECT * FROM comments WHERE thread_id = ? AND created_at <= ? "
            "ORDER BY created_at, id",
            (thread.thread_id, clock.isoformat()),
        ).fetchall()
        resolved = (
            thread.resolved_at is not None and thread.resolved_at <= clock
        )
        views.append(
            ThreadView(
                thread_id=thread.thread_id,
                ref_kind=thread.ref_kind,
                ref_id=thread.ref_id,
                created_at=thread.created_at,
                resolved_at=thread.resolved_at if resolved else None,
                resolved_by=thread.resolved_by if resolved else None,
                decision=thread.decision if resolved else None,
                comments=tuple(_row_to_comment(comment_row) for comment_row in comment_rows),
            )
        )
    return views
