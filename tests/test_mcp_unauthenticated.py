"""The unauthenticated MCP boundary returns a named, path-free refusal (#51).

The authorizer has its own missing-token test, but the server wraps every tool
and resource. This file pins what a caller actually receives at that boundary:
a stable code, no traceback, no absolute path, and one denied audit row.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from janus.mcp.auth import AuditLedger, authorizer_from_env
from janus.mcp.server import build_server
from janus.memory.store import JanusStore

AS_OF = "2026-01-01T00:00:00+00:00"
EXPECTED = {"code": "token_invalid", "message": "missing caller token"}


def _server():
    pytest.importorskip("mcp")
    store = JanusStore(":memory:")
    # ``env={}`` is the fail-closed registry: no caller token is configured and
    # none is supplied with the call.
    return store, build_server(store, authorizer=authorizer_from_env(store, env={}))


def _call(server, name: str, **arguments):
    return asyncio.run(server.call_tool(name, arguments))


def _read_text(server, uri: str) -> str:
    contents = asyncio.run(server.read_resource(uri))
    return next(iter(contents)).content


def test_an_unauthenticated_tool_call_has_a_named_structured_error() -> None:
    store, server = _server()
    result = _call(
        server,
        "janus_as_of_query",
        entity_id="ACME",
        as_of=AS_OF,
    )

    assert result.is_error is False
    assert result.structured_content == {"error": EXPECTED}
    text = result.content[0].text
    assert "Traceback" not in text
    assert "/Users/" not in text and "/tmp/" not in text
    assert "reader-token" not in text


def test_an_unauthenticated_resource_returns_the_same_named_error() -> None:
    _, server = _server()
    payload = json.loads(_read_text(server, "janus://theses"))

    assert payload == {"error": EXPECTED}


def test_one_denied_call_writes_exactly_one_audit_row() -> None:
    store, server = _server()
    _call(server, "janus_thesis_list")

    rows = AuditLedger(store).query(decision="denied")
    assert len(rows) == 1
    row = rows[0]
    assert row["tool"] == "janus_thesis_list"
    assert row["caller_id"] == "unknown"
    assert row["code"] == "token_invalid"
    assert row["detail"] == "missing caller token"


def test_each_boundary_leaves_its_own_denied_row() -> None:
    store, server = _server()
    _call(server, "janus_thesis_list")
    _read_text(server, "janus://theses")

    rows = AuditLedger(store).query(decision="denied")
    assert [row["tool"] for row in rows] == ["janus_thesis_list", "janus://theses"]
    assert {row["code"] for row in rows} == {"token_invalid"}
