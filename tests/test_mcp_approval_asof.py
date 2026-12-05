"""#503: `janus_mcp_approval_list(as_of=…)` is a point-in-time view, not a filter.

A row created before the instant but decided or executed after it used to arrive
with its current decision — knowledge from the future of that instant. These
tests pin the truncation, the envelope that says which view answered, and the
argument that fails closed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from janus.mcp.auth import ApprovalLedger, Approval, TokenRegistry, Authorizer
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
LATER = T0 + timedelta(hours=2)


def _ledger(store: JanusStore) -> ApprovalLedger:
    return ApprovalLedger(store)


def _admin(store: JanusStore) -> JanusService:
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "admin", "token": "admin-token", "scopes": ["read", "admin"]}]}
    )
    authorizer = Authorizer(
        store,
        tokens=registry,
        caller_token="admin-token",
        write_approvals_enabled=True,
        approval_ttl_seconds=900,
        clock=lambda: T0,
    )
    return JanusService(store, authorizer=authorizer)


def _approved_after(store: JanusStore) -> Approval:
    """One approval created at T0, approved at LATER."""

    ledger = _ledger(store)
    approval = ledger.create(
        caller_id="writer",
        tool="janus_thesis_record",
        argument_hash="hash-1",
        now=T0,
        ttl_seconds=900,
    )
    ledger.decide(approval.id, "approved", "admin@example", LATER)
    return approval


def test_a_decision_made_after_the_instant_reads_as_pending() -> None:
    store = JanusStore(":memory:")
    approval = _approved_after(store)

    before = _ledger(store).query(T0 + timedelta(minutes=1))

    assert [row.id for row in before] == [approval.id]
    assert before[0].decision == "pending"
    assert before[0].decided_by is None
    assert before[0].decided_at is None


def test_an_execution_after_the_instant_reads_as_not_executed() -> None:
    store = JanusStore(":memory:")
    approval = _approved_after(store)
    assert _ledger(store).claim(approval.id, LATER + timedelta(minutes=5))

    before = _ledger(store).query(LATER + timedelta(minutes=1))

    assert before[0].decision == "approved"
    assert before[0].executed_at is None


def test_a_current_read_shows_the_decision_and_the_execution() -> None:
    store = JanusStore(":memory:")
    approval = _approved_after(store)
    assert _ledger(store).claim(approval.id, LATER + timedelta(minutes=5))

    [row] = _ledger(store).query(None)

    assert row.decision == "approved"
    assert row.decided_by == "admin@example"
    assert row.executed_at is not None


def test_now_and_point_in_time_agree_when_nothing_happened_later() -> None:
    """AC3: the truncation must not truncate the present.

    The envelope (`view`, `as_of`) is the only intended difference, so this
    compares the approval rows themselves.
    """

    store = JanusStore(":memory:")
    ledger = _ledger(store)
    ledger.create(
        caller_id="writer",
        tool="janus_thesis_record",
        argument_hash="hash-2",
        now=T0,
        ttl_seconds=900,
    )

    current = [row.to_dict() for row in ledger.query(None)]
    at_now = [row.to_dict() for row in ledger.query(T0 + timedelta(seconds=1))]

    assert current == at_now


def test_the_service_says_which_view_answered() -> None:
    store = JanusStore(":memory:")
    approval = _approved_after(store)
    service = _admin(store)

    [current] = service.list_approvals(None)
    [point] = service.list_approvals(T0 + timedelta(minutes=1))

    assert current["view"] == "current" and current["as_of"] is None
    assert current["decision"] == "approved"
    assert point["view"] == "point_in_time"
    assert point["as_of"] == (T0 + timedelta(minutes=1)).isoformat()
    assert point["decision"] == "pending"
    assert point["id"] == approval.id


def test_a_future_instant_does_not_leak_a_later_decision() -> None:
    """AC4: the row exists at `as_of`, but nothing after it may show through."""

    store = JanusStore(":memory:")
    _approved_after(store)

    [row] = _admin(store).list_approvals(T0.isoformat())

    assert row["decided_at"] is None and row["executed_at"] is None
    assert row["decision"] == "pending"


@pytest.mark.parametrize(
    "value",
    ["2026-01-02T00:00:00", "not-a-timestamp", "2100-01-01T00:00:00Z"],
)
def test_the_instant_argument_fails_closed(value: str) -> None:
    store = JanusStore(":memory:")

    with pytest.raises(ValueError):
        _admin(store).list_approvals(value)
