"""#497: an approval the requesting caller decided itself is not an approval.

The write path is approval-first, but nothing compared the caller that asked for
an approval with the caller that decided it. One token holding both ``write``
and ``admin`` could therefore approve its own write and execute it in the same
call: the control existed as a formality only for that token, and the threat
model recorded the residual rather than a rule.

These tests pin the rule at both ends: the refusal is typed and audited, it
happens *before* the approval is claimed so the artefact survives, a second
admin can still decide, and the documented two-token path still executes exactly
once.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from janus.mcp.auth import (
    AuditLedger,
    AuthorizationError,
    Authorizer,
    TokenRegistry,
    authorizer_from_env,
)
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _tokens() -> TokenRegistry:
    return TokenRegistry.from_mapping(
        {
            "callers": [
                {"id": "solo", "token": "solo-token", "scopes": ["read", "write", "admin"]},
                {"id": "writer", "token": "writer-token", "scopes": ["read", "write"]},
                {"id": "approver", "token": "approver-token", "scopes": ["read", "admin"]},
            ]
        }
    )


def _service(
    store: JanusStore,
    token: str,
    *,
    require_separate_approver: bool = True,
    clock: Clock | None = None,
) -> JanusService:
    authorizer = Authorizer(
        store,
        tokens=_tokens(),
        caller_token=token,
        write_approvals_enabled=True,
        approval_ttl_seconds=900,
        clock=clock or Clock(),
        require_separate_approver=require_separate_approver,
    )
    return JanusService(store, authorizer=authorizer)


def _thesis_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "entity_id": "ACME",
        "statement": "ACME holds its trend.",
        "horizon": "1M",
        "as_of": "2026-01-01T00:00:00+00:00",
        "falsifiers": ["close below the 50-day average"],
    }
    args.update(overrides)
    return args


def _expect(code: str, call, *args: Any, **kwargs: Any) -> AuthorizationError:
    with pytest.raises(AuthorizationError) as excinfo:
        call(*args, **kwargs)
    assert excinfo.value.code == code, excinfo.value.to_dict()
    return excinfo.value


def test_self_approval_is_refused_and_the_approval_is_not_consumed() -> None:
    store = JanusStore(":memory:")
    solo = _service(store, "solo-token")

    required = _expect("approval_required", solo.create_thesis, **_thesis_args())
    solo.decide_approval(required.approval_id, "approve")

    refused = _expect("self_approval_refused", solo.create_thesis, **_thesis_args())
    assert refused.approval_id == required.approval_id
    assert store.list_theses() == []

    # Not consumed: the row the caller decided itself is still there, unexecuted,
    # so a second admin can act on the replacement this refusal created.
    approvals = {row["id"]: row for row in solo.list_approvals()}
    original = approvals[required.approval_id]
    assert original["decision"] == "approved"
    assert original["decided_by"] == "solo"
    assert original["executed_at"] is None

    replacement = approvals[refused.to_dict()["next_approval_id"]]
    assert replacement["decision"] == "pending"
    assert replacement["caller_id"] == "solo"

    audit = AuditLedger(store).query(decision="denied")
    codes = [row["code"] for row in audit]
    assert codes[-1] == "self_approval_refused"
    assert codes.count("self_approval_refused") == 1
    assert audit[-1]["tool"] == "janus_thesis_create"
    assert audit[-1]["decision"] == "denied"


def test_the_refusal_payload_names_the_rule_and_never_a_token() -> None:
    store = JanusStore(":memory:")
    solo = _service(store, "solo-token")
    required = _expect("approval_required", solo.create_thesis, **_thesis_args())
    solo.decide_approval(required.approval_id, "approve")
    refused = _expect("self_approval_refused", solo.create_thesis, **_thesis_args())

    payload = refused.to_dict()
    assert payload["tool"] == "janus_thesis_create"
    assert payload["caller_id"] == "solo"
    assert payload["message"] == (
        f"approval {required.approval_id} for janus_thesis_create was decided by "
        "the requesting caller; a second admin caller must approve it"
    )
    rendered = json.dumps(payload)
    assert "solo-token" not in rendered
    assert "token_sha256" not in rendered


def test_a_second_admin_approves_and_the_write_executes_exactly_once() -> None:
    store = JanusStore(":memory:")
    writer = _service(store, "writer-token")
    approver = _service(store, "approver-token")

    required = _expect("approval_required", writer.create_thesis, **_thesis_args())
    approver.decide_approval(required.approval_id, "approve")
    created = writer.create_thesis(**_thesis_args())
    assert created["entity_id"] == "ACME"
    assert len(store.list_theses()) == 1

    row = {item["id"]: item for item in approver.list_approvals()}[required.approval_id]
    assert row["executed_at"] is not None
    assert row["decided_by"] == "approver"

    _expect("approval_consumed", writer.create_thesis, **_thesis_args())
    assert len(store.list_theses()) == 1


def test_the_replacement_approval_lets_a_second_admin_through() -> None:
    store = JanusStore(":memory:")
    solo = _service(store, "solo-token")
    approver = _service(store, "approver-token")

    required = _expect("approval_required", solo.create_thesis, **_thesis_args())
    solo.decide_approval(required.approval_id, "approve")
    refused = _expect("self_approval_refused", solo.create_thesis, **_thesis_args())

    approver.decide_approval(refused.to_dict()["next_approval_id"], "approve")
    created = solo.create_thesis(**_thesis_args())
    assert created["entity_id"] == "ACME"
    assert len(store.list_theses()) == 1


def test_a_self_decision_that_denies_stays_a_denial() -> None:
    store = JanusStore(":memory:")
    solo = _service(store, "solo-token")

    required = _expect("approval_required", solo.create_thesis, **_thesis_args())
    solo.decide_approval(required.approval_id, "deny")
    denied = _expect("approval_denied", solo.create_thesis, **_thesis_args())
    assert denied.approval_id == required.approval_id
    assert store.list_theses() == []


def test_a_pending_approval_is_still_approval_required() -> None:
    store = JanusStore(":memory:")
    solo = _service(store, "solo-token")

    first = _expect("approval_required", solo.create_thesis, **_thesis_args())
    second = _expect("approval_required", solo.create_thesis, **_thesis_args())
    assert second.approval_id == first.approval_id
    assert store.list_theses() == []


def test_flag_off_restores_self_approval_and_logs_the_downgrade(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = JanusStore(":memory:")
    env = {
        "JANUS_MCP_TOKENS": json.dumps(
            {
                "callers": [
                    {
                        "id": "solo",
                        "token": "solo-token",
                        "scopes": ["read", "write", "admin"],
                    }
                ]
            }
        ),
        "JANUS_MCP_TOKEN": "solo-token",
        "JANUS_MCP_WRITE_APPROVALS": "1",
        "JANUS_MCP_REQUIRE_SEPARATE_APPROVER": "0",
    }
    with caplog.at_level(logging.INFO, logger="janus.mcp.auth"):
        authorizer = authorizer_from_env(store, env=env, clock=Clock())
    solo = JanusService(store, authorizer=authorizer)

    required = _expect("approval_required", solo.create_thesis, **_thesis_args())
    solo.decide_approval(required.approval_id, "approve")
    created = solo.create_thesis(**_thesis_args())
    assert created["entity_id"] == "ACME"

    messages = [record.getMessage() for record in caplog.records]
    assert messages == ["mcp: separate approver disabled; a write+admin caller may self-approve"]


def test_a_non_boolean_flag_is_refused_and_the_variable_is_named() -> None:
    store = JanusStore(":memory:")
    # A ``ValueError`` naming the variable, never a guess in either direction.
    for raw in ("yes please", "on-false", "2"):
        with pytest.raises(ValueError) as excinfo:
            authorizer_from_env(store, env={"JANUS_MCP_REQUIRE_SEPARATE_APPROVER": raw})
        assert "JANUS_MCP_REQUIRE_SEPARATE_APPROVER" in str(excinfo.value)
        assert repr(raw) in str(excinfo.value)


def test_an_expired_self_approval_still_expires_first() -> None:
    """The TTL check outranks the new rule, so the caller learns the real cause."""

    store = JanusStore(":memory:")
    clock = Clock()
    solo_authorizer = Authorizer(
        store,
        tokens=_tokens(),
        caller_token="solo-token",
        write_approvals_enabled=True,
        approval_ttl_seconds=60,
        clock=clock,
        require_separate_approver=True,
    )
    solo = JanusService(store, authorizer=solo_authorizer)
    required = _expect("approval_required", solo.create_thesis, **_thesis_args())
    solo.decide_approval(required.approval_id, "approve")

    clock.now = T0 + timedelta(seconds=61)
    expired = _expect("approval_expired", solo.create_thesis, **_thesis_args())
    assert expired.approval_id == required.approval_id
