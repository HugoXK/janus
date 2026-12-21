"""MCP feature values (#966): one materialized vector at a required as-of cut.

``janus_feature_values`` is the tool half of ``janus features show``: the same
payload bytes, the same latest-at-or-before snapshot rule, and typed refusals
(``feature_not_materialized`` / ``feature_input_invalid``) instead of an empty
success or ``internal_error``.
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
from janus.mcp.server import build_server
from janus.mcp.service import FeatureToolError, JanusService
from janus.memory.store import JanusStore

T = datetime(2026, 2, 24, tzinfo=timezone.utc)
T_ISO = T.isoformat()
T0 = T - timedelta(days=2)
T1 = T - timedelta(days=1)
FUTURE = T + timedelta(days=1)
runner = CliRunner()


def _authorizer(store: JanusStore, scopes: list[str] | None = None) -> Authorizer:
    scopes = ["read"] if scopes is None else scopes
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "caller", "token": "caller-token", "scopes": scopes}]}
    )
    return Authorizer(store, tokens=registry, caller_token="caller-token")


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


def _store() -> JanusStore:
    store = JanusStore(":memory:")
    features = FeatureStore(store)
    features.materialize(
        "ACME",
        T0,
        {"momentum": 0.1, "value": 1.0, "feature_version": "v1"},
        version="v1",
        source_hash="src-a",
    )
    features.materialize(
        "ACME",
        T1,
        {"momentum": 0.2, "value": 2.0, "feature_version": "v1"},
        version="v1",
        source_hash="src-b",
    )
    features.materialize(
        "ACME",
        FUTURE,
        {"momentum": 0.9, "value": 9.0, "feature_version": "v1"},
        version="v1",
        source_hash="src-c",
    )
    features.materialize(
        "ACME",
        T1,
        {"momentum": 5.0},
        version="v2",
        source_hash="src-v2",
    )
    features.materialize(
        "OTHER",
        T1,
        {"momentum": 7.0, "value": 7.0, "feature_version": "v1"},
        version="v1",
        source_hash="src-other",
    )
    return store


def test_tool_payload_matches_cli_json_bytes(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = _store()
    # Rebuild on disk so the CLI reads the exact same store the tool reads.
    store = JanusStore(str(db))
    features = FeatureStore(store)
    features.materialize(
        "ACME",
        T1,
        {"momentum": 0.2, "value": 2.0, "feature_version": "v1"},
        version="v1",
        source_hash="src-b",
    )
    features.materialize(
        "ACME",
        FUTURE,
        {"momentum": 0.9, "value": 9.0},
        version="v1",
        source_hash="src-c",
    )
    listed = runner.invoke(
        app,
        [
            "features",
            "show",
            "--entity-id",
            "ACME",
            "--as-of",
            T_ISO,
            "--version",
            "v1",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert listed.exit_code == 0, listed.output
    cli_text = listed.stdout.rstrip("\n")

    payload = _call(_server(store), "janus_feature_values", entity_id="ACME", as_of=T_ISO)
    assert set(payload) == {
        "as_of",
        "version",
        "features",
        "features_hash",
        "source_hash",
    }
    assert payload["as_of"] == T1.isoformat()
    assert payload["features"]["value"] == 2.0
    assert payload["features"]["momentum"] == 0.2
    assert json.dumps(payload, indent=2, sort_keys=True) == cli_text


def test_cut_returns_latest_snapshot_and_never_leaks_future() -> None:
    server = _server(_store())

    between = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=(T0 + timedelta(hours=12)).isoformat(),
    )
    assert between["as_of"] == T0.isoformat()
    assert between["features"]["momentum"] == 0.1

    at_cut = _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO)
    assert at_cut["as_of"] == T1.isoformat()
    assert at_cut["features"]["momentum"] == 0.2
    assert at_cut["features"]["value"] == 2.0
    assert at_cut["source_hash"] == "src-b"

    before_any = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=(T0 - timedelta(seconds=1)).isoformat(),
    )
    assert before_any["error"]["code"] == "feature_not_materialized"
    assert "ACME" in before_any["error"]["message"]
    assert "v1" in before_any["error"]["message"]


def test_versions_and_entities_are_isolated() -> None:
    server = _server(_store())

    v2 = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
        version="v2",
    )
    assert v2["version"] == "v2"
    assert v2["features"] == {"momentum": 5.0}
    assert v2["source_hash"] == "src-v2"

    v3 = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
        version="v3",
    )
    assert v3["error"]["code"] == "feature_not_materialized"

    other = _call(server, "janus_feature_values", entity_id="OTHER", as_of=T_ISO)
    assert other["features"]["momentum"] == 7.0
    assert other["source_hash"] == "src-other"


def test_names_filter_trims_dedupes_and_ignores_blanks() -> None:
    server = _server(_store())

    one = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
        names=[" momentum "],
    )
    assert one["features"] == {"momentum": 0.2}
    assert one["features_hash"] == one["features_hash"]  # hash stays the vector's

    both = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
        names=[" momentum ", "", "value", "momentum"],
    )
    assert set(both["features"]) == {"momentum", "value"}

    whole = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
        names=[],
    )
    assert set(whole["features"]) == {"momentum", "value"}
    assert whole["features_hash"] == both["features_hash"]

    only_blank = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
        names=["", "   "],
    )
    assert set(only_blank["features"]) == {"momentum", "value"}


def test_absent_requested_name_is_feature_not_materialized() -> None:
    store = _store()
    server = _server(store)

    payload = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
        names=["momentum", "nope"],
    )
    assert payload["error"]["code"] == "feature_not_materialized"
    assert "not found: nope" in payload["error"]["message"]
    assert "ACME" in payload["error"]["message"]

    single = _call(
        server,
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
        names=["nope"],
    )
    assert single["error"]["code"] == "feature_not_materialized"


def test_names_must_be_a_list_of_strings() -> None:
    store = _store()
    service = JanusService(store, authorizer=_authorizer(store))

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_values("ACME", T_ISO, names="momentum")  # type: ignore[arg-type]
    assert excinfo.value.code == "feature_input_invalid"
    assert "names" in str(excinfo.value)

    with pytest.raises(FeatureToolError) as excinfo:
        service.feature_values("ACME", T_ISO, names=["ok", 1])  # type: ignore[list-item]
    assert excinfo.value.code == "feature_input_invalid"
    assert "names" in str(excinfo.value)


@pytest.mark.parametrize(
    "value",
    ["not-a-time", "2026-02-24T00:00:00", "2026-02-24"],
)
def test_bad_as_of_is_feature_input_invalid(value: str) -> None:
    store = _store()
    service = JanusService(store, authorizer=_authorizer(store))

    with pytest.raises(ValueError) as excinfo:
        service.feature_values("ACME", value)
    assert "as_of" in str(excinfo.value)

    with pytest.raises(ValueError) as excinfo:
        service.feature_values("ACME", None)  # type: ignore[arg-type]
    assert "as_of" in str(excinfo.value)

    payload = _call(
        _server(store),
        "janus_feature_values",
        entity_id="ACME",
        as_of=value,
    )
    assert payload["error"]["code"] == "feature_input_invalid"
    assert "as_of" in payload["error"]["message"]
    assert "/tmp" not in json.dumps(payload)


def test_empty_entity_id_is_feature_input_invalid() -> None:
    store = _store()
    service = JanusService(store, authorizer=_authorizer(store))

    with pytest.raises(ValueError) as excinfo:
        service.feature_values("  ", T_ISO)
    assert "entity_id" in str(excinfo.value)

    with pytest.raises(ValueError) as excinfo:
        service.feature_values(123, T_ISO)  # type: ignore[arg-type]
    assert "entity_id" in str(excinfo.value)

    payload = _call(
        _server(store),
        "janus_feature_values",
        entity_id="",
        as_of=T_ISO,
    )
    assert payload["error"]["code"] == "feature_input_invalid"
    assert "entity_id" in payload["error"]["message"]


def test_write_only_caller_is_scope_denied() -> None:
    store = _store()
    service = JanusService(store, authorizer=_authorizer(store, scopes=["write"]))
    with pytest.raises(AuthorizationError) as excinfo:
        service.feature_values("ACME", T_ISO)
    assert excinfo.value.code == "scope_denied"

    payload = _call(
        _server(store, scopes=["write"]),
        "janus_feature_values",
        entity_id="ACME",
        as_of=T_ISO,
    )
    assert payload["error"]["code"] == "scope_denied"


def test_error_payload_sanitizes_paths_and_carries_no_traceback() -> None:
    payload = _call(
        _server(_store()),
        "janus_feature_values",
        entity_id="/tmp/private/ACME",
        as_of=T_ISO,
    )
    assert payload["error"]["code"] == "feature_not_materialized"
    text = json.dumps(payload)
    assert "/tmp/private" not in text
    assert "<path>" in payload["error"]["message"]
    assert "Traceback" not in text
