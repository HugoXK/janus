"""MCP feature entry (#965): one catalog entry at a required as-of cut.

``janus_feature_entry`` is the tool half of ``janus features entry``: same
payload bytes, same visibility/deprecation/staleness refusals, with stable
error codes instead of ``internal_error``.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.feature_catalog import FeatureCatalog
from janus.analysis.feature_store import FeatureStore
from janus.cli import app
from janus.mcp.auth import Authorizer, AuthorizationError, TokenRegistry
from janus.mcp.server import build_server
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore

T = datetime(2026, 2, 24, tzinfo=timezone.utc)
T_ISO = T.isoformat()
EARLY = T - timedelta(days=10)
LATE = T + timedelta(days=1)
BEFORE_EARLY = T - timedelta(days=11)
SOURCE = {"source": "tiingo:prices", "as_of": "2026-02-20T00:00:00+00:00"}
ENTRY_FIELDS = {
    "name",
    "version",
    "description",
    "owner",
    "lineage",
    "freshness_slo_seconds",
    "deprecated_at",
    "recorded_at",
    "last_computed_at",
    "age_seconds",
    "stale",
}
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


def _record(
    catalog: FeatureCatalog,
    name: str,
    *,
    recorded_at: datetime = EARLY,
    deprecated_at: datetime | None = None,
) -> str:
    return catalog.record(
        name,
        "v1",
        description=f"{name} description",
        owner="quant-research",
        lineage=[dict(SOURCE)],
        freshness_slo_seconds=86400,
        recorded_at=recorded_at,
        deprecated_at=deprecated_at,
    )


def _materialize(store: JanusStore, name: str, computed_at: datetime) -> None:
    FeatureStore(store).materialize(
        "ACME",
        computed_at,
        {name: 0.5, "feature_version": "v1"},
        version="v1",
    )
    with store.locked():
        with store.connection:
            store.connection.execute(
                "UPDATE feature_value SET computed_at = ? WHERE name = ? AND version = ?",
                (computed_at.isoformat(), name, "v1"),
            )


def _store(db: str = ":memory:") -> JanusStore:
    store = JanusStore(db)
    catalog = FeatureCatalog(store)
    _record(catalog, "momentum")
    _record(catalog, "late_feature", recorded_at=LATE)
    _record(catalog, "deprecated", deprecated_at=T - timedelta(days=1))
    _record(catalog, "stale")
    _record(catalog, "never_materialized")
    _materialize(store, "momentum", T - timedelta(hours=1))
    _materialize(store, "stale", T - timedelta(days=3))
    return store


def test_tool_payload_matches_cli_json_bytes(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = _store(str(db))
    listed = runner.invoke(
        app,
        [
            "features",
            "entry",
            "momentum",
            "--version",
            "v1",
            "--as-of",
            T_ISO,
            "--db",
            str(db),
            "--json",
        ],
    )
    assert listed.exit_code == 0, listed.output
    cli_text = listed.stdout.rstrip("\n")

    payload = _call(
        _server(store), "janus_feature_entry", name="momentum", as_of=T_ISO
    )
    assert set(payload) == ENTRY_FIELDS
    assert payload["stale"] is False
    assert json.dumps(payload, indent=2, sort_keys=True) == cli_text


def test_as_of_cut_controls_visibility_and_deprecation() -> None:
    store = _store()
    server = _server(store)

    hidden = _call(server, "janus_feature_entry", name="late_feature", as_of=T_ISO)
    assert hidden["error"]["code"] == "feature_unknown"
    late = _call(
        server,
        "janus_feature_entry",
        name="late_feature",
        as_of=LATE.isoformat(),
    )
    assert late["name"] == "late_feature"

    before = _call(
        server,
        "janus_feature_entry",
        name="momentum",
        as_of=BEFORE_EARLY.isoformat(),
    )
    assert before["error"]["code"] == "feature_unknown"

    earlier = _call(
        server,
        "janus_feature_entry",
        name="deprecated",
        as_of=(T - timedelta(days=5)).isoformat(),
    )
    assert earlier["name"] == "deprecated"
    deprecated = _call(
        server, "janus_feature_entry", name="deprecated", as_of=T_ISO
    )
    assert deprecated["error"]["code"] == "feature_deprecated"


def test_unknown_name_and_unknown_version_are_named_refusals() -> None:
    server = _server(_store())

    unknown = _call(server, "janus_feature_entry", name="nope", as_of=T_ISO)
    assert unknown["error"]["code"] == "feature_unknown"
    assert "nope" in unknown["error"]["message"]

    version = _call(
        server, "janus_feature_entry", name="momentum", as_of=T_ISO, version="v2"
    )
    assert version["error"]["code"] == "feature_version_unknown"
    assert "v2" in version["error"]["message"]

    empty = _call(server, "janus_feature_entry", name="", as_of=T_ISO)
    assert empty["error"]["code"] == "feature_input_invalid"


def test_require_fresh_passes_fresh_and_refuses_stale() -> None:
    server = _server(_store())

    fresh = _call(
        server,
        "janus_feature_entry",
        name="momentum",
        as_of=T_ISO,
        require_fresh=True,
    )
    assert fresh["stale"] is False

    stale = _call(
        server,
        "janus_feature_entry",
        name="stale",
        as_of=T_ISO,
        require_fresh=True,
    )
    assert stale["error"]["code"] == "feature_stale"

    never = _call(
        server,
        "janus_feature_entry",
        name="never_materialized",
        as_of=T_ISO,
        require_fresh=True,
    )
    assert never["error"]["code"] == "feature_stale"

    plain = _call(server, "janus_feature_entry", name="stale", as_of=T_ISO)
    assert plain["stale"] is True


@pytest.mark.parametrize(
    "value",
    ["not-a-time", "2026-02-24T00:00:00", "2026-02-24"],
)
def test_naive_or_unparseable_as_of_is_feature_input_invalid(value: str) -> None:
    store = _store()
    service = JanusService(store, authorizer=_authorizer(store))

    with pytest.raises(ValueError) as excinfo:
        service.feature_entry("momentum", value)
    assert "as_of" in str(excinfo.value)

    with pytest.raises(ValueError) as excinfo:
        service.feature_entry("momentum", None)  # type: ignore[arg-type]
    assert "as_of" in str(excinfo.value)

    payload = _call(
        _server(store), "janus_feature_entry", name="momentum", as_of=value
    )
    assert payload["error"]["code"] == "feature_input_invalid"
    assert "as_of" in payload["error"]["message"]
    assert "/tmp" not in json.dumps(payload)


def test_write_only_caller_is_scope_denied() -> None:
    store = _store()
    service = JanusService(store, authorizer=_authorizer(store, scopes=["write"]))
    with pytest.raises(AuthorizationError) as excinfo:
        service.feature_entry("momentum", T_ISO)
    assert excinfo.value.code == "scope_denied"

    payload = _call(
        _server(store, scopes=["write"]),
        "janus_feature_entry",
        name="momentum",
        as_of=T_ISO,
    )
    assert payload["error"]["code"] == "scope_denied"


def test_error_payload_sanitizes_paths_and_carries_no_traceback() -> None:
    payload = _call(
        _server(_store()),
        "janus_feature_entry",
        name="/tmp/private/momentum",
        as_of=T_ISO,
    )
    assert payload["error"]["code"] == "feature_unknown"
    text = json.dumps(payload)
    assert "/tmp/private" not in text
    assert "<path>" in payload["error"]["message"]
    assert "Traceback" not in text
