from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from janus.memory.audit import AuditChain, AuditError
from janus.memory.models import Thesis, ThesisStatus
from janus.memory.migrations import LATEST_VERSION
from janus.memory.store import JanusStore
from janus.memory.threads import (
    ThreadAlreadyResolvedError,
    ThreadError,
    ThreadReferenceError,
    append_comment,
    open_thread,
    resolve_thread,
    threads_as_of,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SCHEMA_VERSION = LATEST_VERSION


def _thesis(store: JanusStore, thesis_id: str = "t1") -> Thesis:
    thesis = Thesis(
        id=thesis_id,
        entity_id="ACME",
        horizon="1M",
        statement="ACME holds its trend.",
        status=ThesisStatus.active,
        created_at=T0,
        as_of=T0,
    )
    store.insert_thesis(thesis)
    return thesis


def _thread(store: JanusStore, ref_kind: str = "thesis", ref_id: str = "t1"):
    _thesis(store)
    return open_thread(store, ref_kind=ref_kind, ref_id=ref_id, created_at=T0)


def _comment(store: JanusStore, thread_id: str, body: str, at: datetime, author: str = "alice"):
    return append_comment(
        store,
        thread_id=thread_id,
        author=author,
        body=body,
        created_at=at,
        ref_kind="thesis",
        ref_id="t1",
    )


def test_append_comment_is_append_only_and_ids_differ() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)
    first = _comment(store, thread.thread_id, "first", T0)
    second = _comment(store, thread.thread_id, "second", T0 + timedelta(hours=1))

    assert first.id != second.id
    rows = store.connection.execute(
        "SELECT id, body FROM comments ORDER BY created_at"
    ).fetchall()
    assert [(row["id"], row["body"]) for row in rows] == [
        (first.id, "first"),
        (second.id, "second"),
    ]

    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute("UPDATE comments SET body = 'rewritten'")
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute("DELETE FROM comments")


def test_resolution_requires_actor_and_decision() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)

    with pytest.raises(ValueError, match="actor"):
        resolve_thread(store, thread.thread_id, actor="", decision="accept")
    with pytest.raises(ValueError, match="decision"):
        resolve_thread(store, thread.thread_id, actor="bob", decision="   ")
    assert threads_as_of(store, ref_id="t1", as_of=T0)[0].resolved_at is None


def test_double_resolve_is_a_typed_audit_error() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)
    resolved = resolve_thread(
        store,
        thread.thread_id,
        actor="bob",
        decision="accept",
        resolved_at=T0 + timedelta(hours=1),
    )
    assert resolved.resolved_by == "bob"

    with pytest.raises(ThreadAlreadyResolvedError) as caught:
        resolve_thread(
            store,
            thread.thread_id,
            actor="carol",
            decision="reject",
            resolved_at=T0 + timedelta(hours=2),
        )
    assert isinstance(caught.value, AuditError)
    assert thread.thread_id in str(caught.value)


def test_every_write_extends_the_verified_audit_chain() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)
    _comment(store, thread.thread_id, "first", T0)
    _comment(store, thread.thread_id, "second", T0 + timedelta(hours=1))
    resolve_thread(
        store,
        thread.thread_id,
        actor="bob",
        decision="accept",
        resolved_at=T0 + timedelta(hours=2),
    )

    chain = AuditChain(store)
    entries = chain.entries()
    assert [entry.seq for entry in entries] == [1, 2, 3, 4]
    assert [entry.kind for entry in entries] == ["thread", "comment", "comment", "thread"]
    assert entries[0].payload["action"] == "open"
    assert entries[1].payload["author"] == "alice"
    assert entries[3].payload["actor"] == "bob"
    assert all(entry.ref_id for entry in entries)
    assert chain.verify().count == 4


def test_threads_as_of_masks_a_future_resolution() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)
    _comment(store, thread.thread_id, "early", T0 + timedelta(hours=1))
    _comment(store, thread.thread_id, "late", T0 + timedelta(minutes=90))
    resolve_thread(
        store,
        thread.thread_id,
        actor="bob",
        decision="accept",
        resolved_at=T0 + timedelta(hours=2),
    )

    assert threads_as_of(store, ref_id="t1", as_of=T0 - timedelta(seconds=1)) == []

    before_comments = threads_as_of(store, ref_id="t1", as_of=T0 + timedelta(minutes=30))
    assert len(before_comments) == 1
    assert before_comments[0].comments == ()
    assert before_comments[0].resolved_at is None

    comments_only = threads_as_of(store, ref_id="t1", as_of=T0 + timedelta(minutes=119))
    assert [comment.body for comment in comments_only[0].comments] == ["early", "late"]
    assert comments_only[0].resolved_at is None

    resolved = threads_as_of(store, ref_id="t1", as_of=T0 + timedelta(hours=3))[0]
    assert resolved.resolved_at == T0 + timedelta(hours=2)
    assert resolved.resolved_by == "bob"
    assert resolved.decision == "accept"


def test_comment_after_resolution_keeps_the_resolution() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)
    resolve_thread(
        store,
        thread.thread_id,
        actor="bob",
        decision="accept",
        resolved_at=T0 + timedelta(hours=1),
    )
    _comment(store, thread.thread_id, "follow-up", T0 + timedelta(hours=2))

    view = threads_as_of(store, ref_id="t1", as_of=T0 + timedelta(hours=3))[0]
    assert view.resolved_at == T0 + timedelta(hours=1)
    assert [comment.body for comment in view.comments] == ["follow-up"]


def test_comments_are_returned_in_time_order_not_insert_order() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)
    _comment(store, thread.thread_id, "later", T0 + timedelta(hours=2))
    _comment(store, thread.thread_id, "earlier", T0 + timedelta(hours=1))

    view = threads_as_of(store, ref_id="t1", as_of=T0 + timedelta(hours=3))[0]
    assert [comment.body for comment in view.comments] == ["earlier", "later"]


def test_comment_and_resolution_cannot_predate_the_thread() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)
    before = T0 - timedelta(seconds=1)

    with pytest.raises(ThreadError, match="predates thread"):
        _comment(store, thread.thread_id, "before", before)
    with pytest.raises(ThreadError, match="predates thread"):
        resolve_thread(
            store,
            thread.thread_id,
            actor="bob",
            decision="accept",
            resolved_at=before,
        )

    assert threads_as_of(store, ref_id="t1", as_of=T0)[0].comments == ()


def test_threads_as_of_requires_a_reference() -> None:
    store = JanusStore(":memory:")
    with pytest.raises(ThreadReferenceError, match="ref_id"):
        threads_as_of(store, as_of=T0)


def test_unknown_ref_kind_and_missing_reference_are_named() -> None:
    store = JanusStore(":memory:")
    _thesis(store)

    with pytest.raises(ThreadReferenceError, match="memo"):
        open_thread(store, ref_kind="memo", ref_id="t1", created_at=T0)
    with pytest.raises(ThreadReferenceError, match="missing"):
        open_thread(store, ref_kind="thesis", ref_id="missing", created_at=T0)
    with pytest.raises(ThreadReferenceError, match="missing"):
        open_thread(store, ref_kind="forecast", ref_id="missing", created_at=T0)

    claim = open_thread(store, ref_kind="claim", ref_id="t1", created_at=T0)
    assert claim.ref_kind == "claim"

    with pytest.raises(ThreadReferenceError, match="nope"):
        resolve_thread(store, "nope", actor="bob", decision="accept")


def test_empty_body_and_naive_timestamps_are_rejected() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)

    with pytest.raises(ValueError, match="comment body is required"):
        _comment(store, thread.thread_id, "", T0)
    with pytest.raises(ValueError, match="comment body is required"):
        _comment(store, thread.thread_id, "   ", T0)
    with pytest.raises(ValueError, match="created_at must be timezone-aware"):
        _comment(store, thread.thread_id, "body", datetime(2026, 1, 1))
    with pytest.raises(ValueError, match="as_of must be timezone-aware"):
        threads_as_of(store, ref_id="t1", as_of=datetime(2026, 1, 1))


def test_append_comment_creates_a_missing_thread_and_migration_is_idempotent() -> None:
    store = JanusStore(":memory:")
    assert store.schema_version == SCHEMA_VERSION
    _thesis(store)

    comment = append_comment(
        store,
        thread_id="thread-explicit",
        author="alice",
        body="first",
        created_at=T0,
        ref_kind="thesis",
        ref_id="t1",
    )
    assert comment.thread_id == "thread-explicit"

    store.init_schema()
    assert store.schema_version == SCHEMA_VERSION
    tables = {
        str(row[0])
        for row in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {"threads", "comments"} <= tables
    assert store.connection.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 1
    assert store.connection.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 1


def test_thread_view_is_reproducible() -> None:
    store = JanusStore(":memory:")
    thread = _thread(store)
    _comment(store, thread.thread_id, "one", T0)
    _comment(store, thread.thread_id, "two", T0 + timedelta(minutes=1))

    left = threads_as_of(store, ref_id="t1", as_of=T0 + timedelta(hours=1))
    right = threads_as_of(store, ref_id="t1", as_of=T0 + timedelta(hours=1))
    assert [view.as_dict() for view in left] == [view.as_dict() for view in right]
    assert left[0].thread_id == thread.thread_id
    assert left[0].ref_kind == "thesis"
    assert left[0].ref_id == "t1"
    assert left[0].created_at == T0
