"""MCP feature history (#967): one feature's rows at an as-of cut, paginated.

``janus_feature_history`` is the tool half of ``janus features history``: the
same newest-first row objects in a paginated envelope, exact ``has_more``, a
legal empty page past the tail, and typed refusals for an empty cut or bad
identifiers.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.feature_store import FeatureStore
from janus.cli import app
from janus.mcp.auth import Authorizer, AuthorizationError, TokenRegistry
from janus.mcp.limits import InputBoundsError, check_limit
from janus.mcp.server import build_server
from janus.mcp.service import FeatureToolError, JanusService
from janus.memory.store import JanusStore

T = datetime(2026, 2, 24, tzinfo=timezone.utc)
T_ISO = T.isoformat()
ROWS = [T - timedelta(days=5 - index) for index in range(5)]
FUTURE = T + timedelta(days=1)
runner = CliRunner()


def _authorizer(store: JanusStore, scopes: list[str] | None = None) -> Authorizer:
    scopes = ["read"] if scopes is None else scopes
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "caller", "token": "caller-token", "scopes": scopes}]}
    )
    return Authorizer(store, tokens=registry, caller_token="caller-token")


def _service(store: JanusStore, scopes: list[str] | None = None) -> JanusService:
    return JanusService(store, authorizer=_authorizer(store, scopes))


def _server(store: JanusStore, scopes: list[str] | None = None):
    pytest.importorskip("mcp")
    return build_server(store, authorizer=_authorizer(store, scopes))


def _call(server, tool: str, **arguments):
    result = asyncio.run(server.call_tool(tool, arguments))
    assert not result.is_error, result
    payload = result.structured_content
    if payload is None:
        return json.loads(result.content[0].text)
    return payload["result"] if set(payload) == {"result"} else payload


def _seed(db: str = ":memory:") -> JanusStore:
    store = JanusStore(db)
    features = FeatureStore(store)
    for index, at in enumerate(ROWS):
        features.materialize(
            "ACME",
            at,
            {"momentum": float(index + 1), "feature_version": "v1"},
            version="v1",
            source_hash=f"src-{index}",
        )
    features.materialize(
        "ACME",
        FUTURE,
        {"momentum": 9.0, "feature_version": "v1"},
        version="v1",
        source_hash="src-future",
    )
    # Another feature, version and entity must never leak into momentum/v1/ACME.
    features.materialize(
        "ACME",
        ROWS[1] - timedelta(hours=1),
        {"value": 101.0},
        version="v1",
        source_hash="src-value-1",
    )
    features.materialize(
        "ACME",
        ROWS[3] - timedelta(hours=1),
        {"value": 103.0},
        version="v1",
        source_hash="src-value-3",
    )
    features.materialize(
        "ACME", ROWS[2], {"momentum": 50.0}, version="v2", source_hash="src-v2"
    )
    features.materialize(
        "OTHER", ROWS[3], {"momentum": 77.0}, version="v1", source_hash="src-other"
    )
    return store


def test_tool_rows_match_cli_json_bytes(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = _seed(str(db))
    listed = runner.invoke(
        app,
        [
            "features",
            "history",
            "--entity-id",
            "ACME",
            "--name",
            "momentum",
            "--as-of",
            T_ISO,
            "--version",
            "v1",
            "--limit",
            "5",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert listed.exit_code == 0, listed.output
    cli_text = listed.stdout.rstrip("\n")

    payload = _call(
        _server(store),
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        limit=5,
    )
    assert set(payload) == {
        "entity_id",
        "requested_as_of",
        "name",
        "version",
        "rows",
        "limit",
        "offset",
        "returned",
        "has_more",
    }
    assert payload["returned"] == 5
    assert payload["has_more"] is False
    assert json.dumps(payload["rows"], indent=2, sort_keys=True) == cli_text


def test_newest_first_and_as_of_cut_excludes_future() -> None:
    server = _server(_seed())

    full = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        limit=10,
    )
    assert [row["value"] for row in full["rows"]] == [5.0, 4.0, 3.0, 2.0, 1.0]
    assert [row["as_of"] for row in full["rows"]] == [
        at.isoformat() for at in reversed(ROWS)
    ]
    assert all(row["value"] != 9.0 for row in full["rows"])
    assert full["requested_as_of"] == T_ISO
    assert full["entity_id"] == "ACME"
    assert full["name"] == "momentum"
    assert full["version"] == "v1"

    # A non-UTC request is still pinned to the same instant and reported in UTC.
    shifted = T.astimezone(timezone(timedelta(hours=8))).isoformat()
    cut = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=shifted,
        limit=10,
    )
    assert cut["requested_as_of"] == T_ISO
    assert [row["value"] for row in cut["rows"]] == [5.0, 4.0, 3.0, 2.0, 1.0]

    earlier = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=ROWS[2].isoformat(),
        limit=10,
    )
    assert [row["value"] for row in earlier["rows"]] == [3.0, 2.0, 1.0]

    before_any = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=(ROWS[0] - timedelta(seconds=1)).isoformat(),
    )
    assert before_any["error"]["code"] == "feature_history_not_found"
    message = before_any["error"]["message"]
    assert "ACME" in message
    assert "momentum" in message
    assert "v1" in message


def test_name_version_and_entity_are_isolated() -> None:
    server = _server(_seed())

    other_name = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="value",
        as_of=T_ISO,
        limit=10,
    )
    assert [row["value"] for row in other_name["rows"]] == [103.0, 101.0]

    other_version = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        version="v2",
    )
    assert other_version["version"] == "v2"
    assert [row["value"] for row in other_version["rows"]] == [50.0]

    other_entity = _call(
        server,
        "janus_feature_history",
        entity_id="OTHER",
        name="momentum",
        as_of=T_ISO,
    )
    assert [row["value"] for row in other_entity["rows"]] == [77.0]

    missing_version = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        version="v3",
    )
    assert missing_version["error"]["code"] == "feature_history_not_found"


def test_pagination_offset_and_has_more() -> None:
    server = _server(_seed())

    first = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        limit=2,
    )
    assert [row["value"] for row in first["rows"]] == [5.0, 4.0]
    assert (first["limit"], first["offset"], first["returned"]) == (2, 0, 2)
    assert first["has_more"] is True

    second = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        limit=2,
        offset=2,
    )
    assert [row["value"] for row in second["rows"]] == [3.0, 2.0]
    assert (second["limit"], second["offset"], second["returned"]) == (2, 2, 2)
    assert second["has_more"] is True

    third = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        limit=2,
        offset=4,
    )
    assert [row["value"] for row in third["rows"]] == [1.0]
    assert (third["limit"], third["offset"], third["returned"]) == (2, 4, 1)
    assert third["has_more"] is False

    tail = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        limit=2,
        offset=3,
    )
    assert [row["value"] for row in tail["rows"]] == [2.0, 1.0]
    assert tail["has_more"] is False

    exact = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
        limit=5,
    )
    assert exact["returned"] == 5
    assert exact["has_more"] is False

    # Past the tail is a legal empty page, not an error.
    for offset in (5, 99):
        empty = _call(
            server,
            "janus_feature_history",
            entity_id="ACME",
            name="momentum",
            as_of=T_ISO,
            limit=2,
            offset=offset,
        )
        assert empty["rows"] == []
        assert empty["returned"] == 0
        assert empty["has_more"] is False
        assert empty["offset"] == offset

    default = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
    )
    page = check_limit(None)
    assert default["limit"] == page
    assert default["offset"] == 0
    assert default["returned"] == min(5, page)
    assert default["has_more"] is (5 > page)


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"limit": 0}, "limit_out_of_range"),
        ({"limit": -1}, "limit_out_of_range"),
        ({"limit": 100001}, "limit_out_of_range"),
        ({"limit": True}, "limit_out_of_range"),
        ({"limit": "5"}, "limit_out_of_range"),
        ({"offset": -1}, "offset_out_of_range"),
        ({"offset": "1"}, "offset_out_of_range"),
        ({"offset": True}, "offset_out_of_range"),
    ],
)
def test_bounds_refuse_without_clamping(kwargs: dict, code: str) -> None:
    store = _seed()
    with pytest.raises(InputBoundsError) as excinfo:
        _service(store).feature_history("ACME", "momentum", T_ISO, **kwargs)
    assert excinfo.value.code == code

    # The MCP schema coerces bool/int-like strings; the service refuses non-int
    # values before any store access.
    if not isinstance(next(iter(kwargs.values())), (bool, str)):
        payload = _call(
            _server(store),
            "janus_feature_history",
            entity_id="ACME",
            name="momentum",
            as_of=T_ISO,
            **kwargs,
        )
        assert payload["error"]["code"] == code


@pytest.mark.parametrize(
    "value",
    ["not-a-time", "2026-02-24T00:00:00", "2026-02-24"],
)
def test_bad_as_of_is_feature_input_invalid(value: str) -> None:
    store = _seed()
    service = _service(store)

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_history("ACME", "momentum", value)
    assert excinfo.value.code == "feature_input_invalid"
    assert "as_of" in str(excinfo.value)

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_history("ACME", "momentum", None)  # type: ignore[arg-type]
    assert excinfo.value.code == "feature_input_invalid"
    assert "as_of" in str(excinfo.value)

    payload = _call(
        _server(store),
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=value,
    )
    assert payload["error"]["code"] == "feature_input_invalid"
    assert "as_of" in payload["error"]["message"]
    assert "/tmp" not in json.dumps(payload)


def test_empty_identifiers_are_feature_input_invalid() -> None:
    store = _seed()
    service = _service(store)

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_history("", "momentum", T_ISO)
    assert excinfo.value.code == "feature_input_invalid"
    assert "entity_id" in str(excinfo.value)

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_history(123, "momentum", T_ISO)  # type: ignore[arg-type]
    assert excinfo.value.code == "feature_input_invalid"
    assert "entity_id" in str(excinfo.value)

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_history("ACME", "  ", T_ISO)
    assert excinfo.value.code == "feature_input_invalid"
    assert "name" in str(excinfo.value)

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_history("ACME", 123, T_ISO)  # type: ignore[arg-type]
    assert excinfo.value.code == "feature_input_invalid"
    assert "name" in str(excinfo.value)

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_history("ACME", "momentum", T_ISO, version="")
    assert excinfo.value.code == "feature_input_invalid"
    assert "version" in str(excinfo.value)

    server = _server(store)
    empty_entity = _call(
        server,
        "janus_feature_history",
        entity_id="",
        name="momentum",
        as_of=T_ISO,
    )
    assert empty_entity["error"]["code"] == "feature_input_invalid"
    assert "entity_id" in empty_entity["error"]["message"]

    empty_name = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="",
        as_of=T_ISO,
    )
    assert empty_name["error"]["code"] == "feature_input_invalid"
    assert "name" in empty_name["error"]["message"]


def test_write_only_caller_is_scope_denied() -> None:
    store = _seed()
    service = _service(store, scopes=["write"])
    with pytest.raises(AuthorizationError) as excinfo:
        service.feature_history("ACME", "momentum", T_ISO)
    assert excinfo.value.code == "scope_denied"

    payload = _call(
        _server(store, scopes=["write"]),
        "janus_feature_history",
        entity_id="ACME",
        name="momentum",
        as_of=T_ISO,
    )
    assert payload["error"]["code"] == "scope_denied"


def test_error_payload_sanitizes_paths_and_carries_no_traceback() -> None:
    server = _server(_seed())

    by_entity = _call(
        server,
        "janus_feature_history",
        entity_id="/tmp/private/ACME",
        name="momentum",
        as_of=T_ISO,
    )
    assert by_entity["error"]["code"] == "feature_history_not_found"
    text = json.dumps(by_entity)
    assert "/tmp/private" not in text
    assert "<path>" in by_entity["error"]["message"]
    assert "Traceback" not in text

    by_name = _call(
        server,
        "janus_feature_history",
        entity_id="ACME",
        name="/tmp/private/momentum",
        as_of=T_ISO,
    )
    assert by_name["error"]["code"] == "feature_history_not_found"
    text = json.dumps(by_name)
    assert "/tmp/private" not in text
    assert "<path>" in by_name["error"]["message"]
    assert "Traceback" not in text
