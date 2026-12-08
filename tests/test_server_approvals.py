from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

from janus.mcp.auth import Authorizer, TokenRegistry
from janus.mcp.service import JanusService
from janus.mcp.team_auth import TeamAuth
from janus.memory.store import JanusStore
from janus.server import make_server

WRITER = "w" * 32
APPROVER = "a" * 32
READER = "r" * 32


def _team_auth() -> TeamAuth:
    return TeamAuth.from_config(
        {
            "tokens": {
                "writer": {"token": WRITER, "scopes": ["read", "write"]},
                "approver": {"token": APPROVER, "scopes": ["read", "admin"]},
                "reader": {"token": READER, "scopes": ["read"]},
            }
        }
    )


def _mcp_tokens() -> TokenRegistry:
    return TokenRegistry.from_mapping(
        {
            "callers": [
                {"id": "writer", "token": WRITER, "scopes": ["read", "write"]},
                {"id": "approver", "token": APPROVER, "scopes": ["read", "admin"]},
                {"id": "reader", "token": READER, "scopes": ["read"]},
            ]
        }
    )


def _request(
    url: str,
    token: str | None = None,
    *,
    method: str = "GET",
    body: Any = None,
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


@pytest.fixture()
def team_server():
    store = JanusStore(":memory:")
    authorizer = Authorizer(
        store,
        tokens=_mcp_tokens(),
        caller_token=WRITER,
        write_approvals_enabled=True,
        approval_ttl_seconds=900,
    )
    service = JanusService(store, authorizer=authorizer)
    with pytest.raises(Exception) as excinfo:
        service.create_thesis(
            entity_id="ACME",
            statement="ACME holds its trend.",
            horizon="1M",
            as_of="2026-01-01T00:00:00+00:00",
            falsifiers=["close below the 50-day average"],
        )
    approval_id = getattr(excinfo.value, "approval_id", None)
    assert approval_id

    server = make_server(
        store, port=0, team_auth=_team_auth(), approvals_enabled=True
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield url, approval_id
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_an_admin_lists_pending_approvals(team_server) -> None:
    url, approval_id = team_server

    status, payload = _request(f"{url}/api/approvals", APPROVER)

    assert status == 200
    assert payload["pending"] == 1
    assert [row["id"] for row in payload["approvals"]] == [approval_id]
    assert payload["approvals"][0]["caller_id"] == "writer"


def test_an_admin_approves_from_the_ui(team_server) -> None:
    url, approval_id = team_server

    status, payload = _request(
        f"{url}/api/approvals/{approval_id}",
        APPROVER,
        method="POST",
        body={"decision": "approve"},
    )

    assert status == 200
    assert payload["approval"]["decision"] == "approved"
    assert payload["approval"]["decided_by"] == "approver"
    status, listed = _request(f"{url}/api/approvals", APPROVER)
    assert status == 200
    assert listed["pending"] == 0


def test_a_second_decision_is_refused_by_name(team_server) -> None:
    url, approval_id = team_server
    assert (
        _request(
            f"{url}/api/approvals/{approval_id}",
            APPROVER,
            method="POST",
            body={"decision": "approve"},
        )[0]
        == 200
    )

    status, payload = _request(
        f"{url}/api/approvals/{approval_id}",
        APPROVER,
        method="POST",
        body={"decision": "deny"},
    )

    assert status == 404
    assert payload["error"] == "approval_invalid"


def test_a_read_only_or_write_caller_cannot_decide(team_server) -> None:
    url, approval_id = team_server

    for token in (READER, WRITER):
        status, payload = _request(
            f"{url}/api/approvals/{approval_id}",
            token,
            method="POST",
            body={"decision": "approve"},
        )
        assert status == 403, token
        assert payload["error"] == "insufficient_scope"


def test_the_ui_requires_a_bearer_token(team_server) -> None:
    url, _ = team_server

    status, payload = _request(f"{url}/api/approvals")

    assert status == 401
    assert payload["error"] == "unauthorized"


def test_a_bad_body_is_a_typed_usage_error(team_server) -> None:
    url, approval_id = team_server

    status, payload = _request(
        f"{url}/api/approvals/{approval_id}",
        APPROVER,
        method="POST",
        body={"decision": "maybe"},
    )

    assert status == 400
    assert payload["error"] == "invalid_request"


def test_an_unconfigured_single_user_server_explains_the_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("JANUS_MCP_TOKEN", "JANUS_MCP_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    store = JanusStore(":memory:")
    server = make_server(store, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, payload = _request(f"{url}/api/approvals")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert status == 409
    assert payload["error"] == "approvals_unconfigured"
    assert "JANUS_MCP_WRITE_APPROVALS=1" in payload["message"]
