"""MCP feature catalog (#910): tool, resource and the CLI share one payload.

The catalog read surface was CLI-only; this pins the MCP half: one
``janus_feature_catalog`` tool with a required timezone-aware ``as_of`` and one
``janus://features`` resource returning the same domain payload as
``janus features catalog --as-of <T> --json`` (plus the MCP ``provenance``
marker).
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
from janus.mcp.limits import InputBoundsError, check_limit
from janus.mcp.compat import SDK_QUERY_TEMPLATES
from janus.mcp.server import build_server
from janus.mcp.service import FeatureToolError, JanusService
from janus.memory.store import JanusStore

T = datetime(2026, 2, 24, tzinfo=timezone.utc)
T_ISO = T.isoformat()
EARLY = T - timedelta(days=10)
LATE = T + timedelta(days=1)
SOURCE = {"source": "tiingo:prices", "as_of": "2026-02-20T00:00:00+00:00"}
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


def _read_text(server, uri: str) -> str:
    contents = asyncio.run(server.read_resource(uri))
    content = next(iter(contents)).content
    return content.decode("utf-8") if isinstance(content, bytes) else content


def _read(server, uri: str) -> dict:
    return json.loads(_read_text(server, uri))


def _record(
    catalog: FeatureCatalog,
    name: str,
    *,
    recorded_at: datetime = EARLY,
    owner: str = "quant-research",
    deprecated_at: datetime | None = None,
) -> str:
    return catalog.record(
        name,
        "v1",
        description=f"{name} description",
        owner=owner,
        lineage=[dict(SOURCE)],
        freshness_slo_seconds=86400,
        recorded_at=recorded_at,
        deprecated_at=deprecated_at,
    )


def _store_with_entries(db: str = ":memory:") -> JanusStore:
    store = JanusStore(db)
    catalog = FeatureCatalog(store)
    _record(catalog, "momentum", recorded_at=EARLY)
    _record(catalog, "late_feature", recorded_at=LATE)
    return store


def test_the_tool_returns_the_cli_payload_bytes(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = _store_with_entries(str(db))
    listed = runner.invoke(
        app, ["features", "catalog", "--as-of", T_ISO, "--db", str(db), "--json"]
    )
    assert listed.exit_code == 0, listed.stdout + listed.stderr
    cli_text = listed.stdout.rstrip("\n")

    server = _server(store)
    payload = _call(server, "janus_feature_catalog", as_of=T_ISO)

    assert [entry["name"] for entry in payload["entries"]] == ["momentum"]
    assert payload["hidden"] == 1
    assert set(payload) == {"as_of", "entries", "hidden", "catalog_hash", "provenance"}
    assert payload["provenance"] == "stored"
    without_marker = {k: v for k, v in payload.items() if k != "provenance"}
    assert json.dumps(without_marker, indent=2, sort_keys=True) == cli_text


def test_the_tool_denies_a_caller_without_read_scope() -> None:
    store = _store_with_entries()
    service = JanusService(store, authorizer=_authorizer(store, scopes=["write"]))
    with pytest.raises(AuthorizationError) as excinfo:
        service.feature_catalog(T_ISO)
    assert excinfo.value.code == "scope_denied"

    server = _server(store, scopes=["write"])
    payload = json.loads(_read_text(server, "janus://features"))
    assert payload["error"]["code"] == "scope_denied"


def test_the_resource_bare_read_uses_the_current_instant() -> None:
    store = JanusStore(":memory:")
    _record(FeatureCatalog(store), "momentum", recorded_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    payload = _read(_server(store), "janus://features")

    assert [entry["name"] for entry in payload["entries"]] == ["momentum"]
    assert payload["hidden"] == 0
    as_of = datetime.fromisoformat(payload["as_of"])
    assert as_of.tzinfo is not None
    assert abs((datetime.now(timezone.utc) - as_of).total_seconds()) < 300


def test_the_resource_cuts_entries_after_the_requested_instant() -> None:
    if not SDK_QUERY_TEMPLATES:
        pytest.skip("mcp 1.x has no query templates; the bare URI cannot name a cut")
    store = _store_with_entries()
    payload = _read(_server(store), f"janus://features?as_of={T_ISO}")

    assert [entry["name"] for entry in payload["entries"]] == ["momentum"]
    assert payload["hidden"] == 1
    assert payload["as_of"] == T_ISO


def test_the_resource_explicit_cut_matches_the_tool_bytes() -> None:
    if not SDK_QUERY_TEMPLATES:
        pytest.skip("mcp 1.x has no query templates; the bare URI cannot name a cut")
    store = _store_with_entries()
    server = _server(store)
    resource_text = _read_text(server, f"janus://features?as_of={T_ISO}")
    tool = _call(server, "janus_feature_catalog", as_of=T_ISO)

    assert resource_text == json.dumps(tool, indent=2, sort_keys=True)


@pytest.mark.parametrize(
    "value",
    ["not-a-time", "2026-02-24T00:00:00", "2026-02-24"],
)
def test_an_unusable_as_of_is_a_named_refusal(value: str) -> None:
    store = _store_with_entries()
    service = JanusService(store, authorizer=_authorizer(store))

    with pytest.raises(ValueError) as excinfo:
        service.feature_catalog(value)
    assert "as_of" in str(excinfo.value)

    payload = _call(_server(store), "janus_feature_catalog", as_of=value)
    assert payload["error"]["code"] == "feature_input_invalid"
    assert payload["error"]["message"].startswith("as_of")


# --- #965-#967: feature entry, values and history tools ---
BEFORE_EARLY = T - timedelta(days=11)
ROWS = [T - timedelta(days=5 - index) for index in range(5)]
FUTURE = T + timedelta(days=1)
SOURCE = {"source": "tiingo:prices", "as_of": "2026-02-20T00:00:00+00:00"}
ENTRY_FIELDS = {
    "name", "version", "description", "owner", "lineage", "freshness_slo_seconds",
    "deprecated_at", "recorded_at", "last_computed_at", "age_seconds", "stale",
    "provenance",
}
HISTORY_FIELDS = {
    "entity_id", "requested_as_of", "name", "version", "rows", "limit", "offset",
    "returned", "has_more", "provenance",
}
runner = CliRunner()


def _call(server, tool: str, **arguments):
    result = asyncio.run(server.call_tool(tool, arguments))
    assert not result.is_error, result
    payload = result.structured_content
    if payload is None:
        return json.loads(result.content[0].text)
    return payload["result"] if set(payload) == {"result"} else payload


def _mat(store, entity, at, features, version="v1", source="src", computed=None):
    FeatureStore(store).materialize(
        entity, at, features, version=version, source_hash=source
    )
    if computed is not None:
        with store.locked(), store.connection:
            store.connection.execute(
                "UPDATE feature_value SET computed_at = ? WHERE entity_id = ? AND as_of = ? AND version = ?",
                (computed.isoformat(), entity, at.isoformat(), version),
            )


def _entry_store(db=":memory:"):
    store = JanusStore(db)
    catalog = FeatureCatalog(store)
    _record(catalog, "momentum")
    _record(catalog, "late_feature", recorded_at=LATE)
    _record(catalog, "deprecated", deprecated_at=T - timedelta(days=1))
    _record(catalog, "stale")
    _record(catalog, "never_materialized")
    _mat(store, "ACME", T - timedelta(hours=1), {"momentum": 0.5, "feature_version": "v1"}, computed=T - timedelta(hours=1))
    _mat(store, "ACME", T - timedelta(days=3), {"stale": 0.5}, computed=T - timedelta(days=3))
    return store


def _history_store(db=":memory:"):
    store = JanusStore(db)
    for index, at in enumerate(ROWS):
        _mat(store, "ACME", at, {"momentum": float(index + 1), "value": float((index + 1) * 10), "feature_version": "v1"}, source=f"src-{index}")
    _mat(store, "ACME", FUTURE, {"momentum": 9.0, "value": 90.0, "feature_version": "v1"}, source="src-future")
    _mat(store, "ACME", ROWS[2], {"momentum": 50.0}, version="v2", source="src-v2")
    _mat(store, "OTHER", ROWS[3], {"momentum": 77.0, "value": 7.0, "feature_version": "v1"}, source="src-other")
    return store


def test_entry_payload_matches_cli_and_as_of_visibility(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = _entry_store(str(db))
    listed = runner.invoke(app, ["features", "entry", "momentum", "--version", "v1", "--as-of", T_ISO, "--db", str(db), "--json"])
    assert listed.exit_code == 0, listed.output
    payload = _call(_server(store), "janus_feature_entry", name="momentum", as_of=T_ISO)
    assert set(payload) == ENTRY_FIELDS and payload["stale"] is False
    assert payload["provenance"] == "stored"
    without_marker = {k: v for k, v in payload.items() if k != "provenance"}
    assert json.dumps(without_marker, indent=2, sort_keys=True) == listed.stdout.rstrip("\n")

    server = _server(_entry_store())
    assert _call(server, "janus_feature_entry", name="late_feature", as_of=T_ISO)["error"]["code"] == "feature_unknown"
    assert _call(server, "janus_feature_entry", name="late_feature", as_of=LATE.isoformat())["name"] == "late_feature"
    assert _call(server, "janus_feature_entry", name="momentum", as_of=BEFORE_EARLY.isoformat())["error"]["code"] == "feature_unknown"
    assert _call(server, "janus_feature_entry", name="deprecated", as_of=(T - timedelta(days=5)).isoformat())["name"] == "deprecated"
    assert _call(server, "janus_feature_entry", name="deprecated", as_of=T_ISO)["error"]["code"] == "feature_deprecated"
    unknown = _call(server, "janus_feature_entry", name="nope", as_of=T_ISO)
    assert unknown["error"]["code"] == "feature_unknown" and "nope" in unknown["error"]["message"]
    version = _call(server, "janus_feature_entry", name="momentum", as_of=T_ISO, version="v2")
    assert version["error"]["code"] == "feature_version_unknown" and "v2" in version["error"]["message"]
    assert _call(server, "janus_feature_entry", name="", as_of=T_ISO)["error"]["code"] == "feature_input_invalid"


def test_entry_require_fresh_and_bad_as_of_scope_hygiene() -> None:
    server = _server(_entry_store())
    assert _call(server, "janus_feature_entry", name="momentum", as_of=T_ISO, require_fresh=True)["stale"] is False
    assert _call(server, "janus_feature_entry", name="stale", as_of=T_ISO, require_fresh=True)["error"]["code"] == "feature_stale"
    assert _call(server, "janus_feature_entry", name="never_materialized", as_of=T_ISO, require_fresh=True)["error"]["code"] == "feature_stale"
    assert _call(server, "janus_feature_entry", name="stale", as_of=T_ISO)["stale"] is True

    store = _entry_store()
    service = JanusService(store, authorizer=_authorizer(store))
    for bad in ("not-a-time", "2026-02-24T00:00:00", None):
        with pytest.raises(FeatureToolError) as excinfo:
            service.feature_entry("momentum", bad)
        assert excinfo.value.code == "feature_input_invalid" and "as_of" in str(excinfo.value)
    denied = _call(_server(store), "janus_feature_entry", name="momentum", as_of="2026-02-24T00:00:00")
    assert denied["error"]["code"] == "feature_input_invalid" and "as_of" in denied["error"]["message"] and "/tmp" not in json.dumps(denied)
    with pytest.raises(AuthorizationError) as excinfo:
        JanusService(store, authorizer=_authorizer(store, ["write"])).feature_entry("momentum", T_ISO)
    assert excinfo.value.code == "scope_denied"
    assert _call(_server(store, ["write"]), "janus_feature_entry", name="momentum", as_of=T_ISO)["error"]["code"] == "scope_denied"
    bad_path = _call(_server(store), "janus_feature_entry", name="/tmp/private/momentum", as_of=T_ISO)
    text = json.dumps(bad_path)
    assert bad_path["error"]["code"] == "feature_unknown" and "/tmp/private" not in text and "<path>" in bad_path["error"]["message"] and "Traceback" not in text


def test_values_cli_bytes_cut_names_and_isolation(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = _history_store(str(db))
    listed = runner.invoke(app, ["features", "show", "--entity-id", "ACME", "--as-of", T_ISO, "--version", "v1", "--db", str(db), "--json"])
    assert listed.exit_code == 0, listed.output
    payload = _call(_server(store), "janus_feature_values", entity_id="ACME", as_of=T_ISO)
    assert set(payload) == {"as_of", "version", "features", "features_hash", "source_hash", "provenance"}
    assert payload["provenance"] == "stored"
    assert payload["as_of"] == ROWS[-1].isoformat() and payload["features"]["momentum"] == 5.0 and payload["features"]["value"] == 50.0
    without_marker = {k: v for k, v in payload.items() if k != "provenance"}
    assert json.dumps(without_marker, indent=2, sort_keys=True) == listed.stdout.rstrip("\n")

    server = _server(_history_store())
    between = _call(server, "janus_feature_values", entity_id="ACME", as_of=(ROWS[1] + timedelta(hours=12)).isoformat())
    assert between["as_of"] == ROWS[1].isoformat() and between["features"]["momentum"] == 2.0
    before = _call(server, "janus_feature_values", entity_id="ACME", as_of=(ROWS[0] - timedelta(seconds=1)).isoformat())
    assert before["error"]["code"] == "feature_not_materialized" and "ACME" in before["error"]["message"] and "v1" in before["error"]["message"]

    whole = _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO, names=[])
    some = _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO, names=[" momentum ", "", "momentum"])
    both = _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO, names=[" momentum ", "", "value", "momentum"])
    assert some["features"] == {"momentum": 5.0}
    assert set(both["features"]) == {"momentum", "value"} and both["features_hash"] == whole["features_hash"]
    assert _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO, names=["", "   "])["features"] == whole["features"]
    absent = _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO, names=["momentum", "nope"])
    assert absent["error"]["code"] == "feature_not_materialized" and "not found: nope" in absent["error"]["message"] and "ACME" in absent["error"]["message"]
    v2 = _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO, version="v2")
    assert v2["version"] == "v2" and v2["features"] == {"momentum": 50.0} and v2["source_hash"] == "src-v2"
    assert _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO, version="v3")["error"]["code"] == "feature_not_materialized"
    other = _call(server, "janus_feature_values", entity_id="OTHER", as_of=T_ISO)
    assert other["features"]["momentum"] == 77.0 and other["source_hash"] == "src-other"


def test_values_bad_input_scope_and_hygiene() -> None:
    store = _history_store()
    service = JanusService(store, authorizer=_authorizer(store))
    for names in ("momentum", ["ok", 1]):
        with pytest.raises(FeatureToolError) as excinfo:
            service.feature_values("ACME", T_ISO, names=names)
        assert excinfo.value.code == "feature_input_invalid" and "names" in str(excinfo.value)
    for bad in ("not-a-time", "2026-02-24T00:00:00", None):
        with pytest.raises(FeatureToolError) as excinfo:
            service.feature_values("ACME", bad)
        assert excinfo.value.code == "feature_input_invalid" and "as_of" in str(excinfo.value)
    for entity in ("", "  ", 123):
        with pytest.raises(FeatureToolError) as excinfo:
            service.feature_values(entity, T_ISO)
        assert excinfo.value.code == "feature_input_invalid" and "entity_id" in str(excinfo.value)
    bad_as_of = _call(_server(store), "janus_feature_values", entity_id="ACME", as_of="2026-02-24T00:00:00")
    assert bad_as_of["error"]["code"] == "feature_input_invalid" and "as_of" in bad_as_of["error"]["message"] and "/tmp" not in json.dumps(bad_as_of)
    empty = _call(_server(store), "janus_feature_values", entity_id="", as_of=T_ISO)
    assert empty["error"]["code"] == "feature_input_invalid" and "entity_id" in empty["error"]["message"]
    with pytest.raises(AuthorizationError) as excinfo:
        JanusService(store, authorizer=_authorizer(store, ["write"])).feature_values("ACME", T_ISO)
    assert excinfo.value.code == "scope_denied"
    assert _call(_server(store, ["write"]), "janus_feature_values", entity_id="ACME", as_of=T_ISO)["error"]["code"] == "scope_denied"
    path = _call(_server(store), "janus_feature_values", entity_id="/tmp/private/ACME", as_of=T_ISO)
    text = json.dumps(path)
    assert path["error"]["code"] == "feature_not_materialized" and "/tmp/private" not in text and "<path>" in path["error"]["message"] and "Traceback" not in text


def test_history_cli_bytes_cut_and_errors(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = _history_store(str(db))
    listed = runner.invoke(app, ["features", "history", "--entity-id", "ACME", "--name", "momentum", "--as-of", T_ISO, "--version", "v1", "--limit", "5", "--db", str(db), "--json"])
    assert listed.exit_code == 0, listed.output
    payload = _call(_server(store), "janus_feature_history", entity_id="ACME", name="momentum", as_of=T_ISO, limit=5)
    assert set(payload) == HISTORY_FIELDS and payload["returned"] == 5 and payload["has_more"] is False
    assert [row["value"] for row in payload["rows"]] == [5.0, 4.0, 3.0, 2.0, 1.0]
    assert [row["as_of"] for row in payload["rows"]] == [at.isoformat() for at in reversed(ROWS)]
    assert json.dumps(payload["rows"], indent=2, sort_keys=True) == listed.stdout.rstrip("\n")

    server = _server(_history_store())
    shifted = _call(server, "janus_feature_history", entity_id="ACME", name="momentum", as_of=T.astimezone(timezone(timedelta(hours=8))).isoformat(), limit=10)
    assert shifted["requested_as_of"] == T_ISO and [row["value"] for row in shifted["rows"]] == [5.0, 4.0, 3.0, 2.0, 1.0]
    earlier = _call(server, "janus_feature_history", entity_id="ACME", name="momentum", as_of=ROWS[2].isoformat(), limit=10)
    assert [row["value"] for row in earlier["rows"]] == [3.0, 2.0, 1.0]
    missing = _call(server, "janus_feature_history", entity_id="ACME", name="momentum", as_of=(ROWS[0] - timedelta(seconds=1)).isoformat())
    message = missing["error"]["message"]
    assert missing["error"]["code"] == "feature_history_not_found" and all(part in message for part in ("ACME", "momentum", "v1"))


def test_history_isolation_and_pagination() -> None:
    server = _server(_history_store())
    value = _call(server, "janus_feature_history", entity_id="ACME", name="value", as_of=T_ISO, limit=10)
    assert [row["value"] for row in value["rows"]] == [50.0, 40.0, 30.0, 20.0, 10.0]
    v2 = _call(server, "janus_feature_history", entity_id="ACME", name="momentum", as_of=T_ISO, version="v2")
    assert v2["version"] == "v2" and [row["value"] for row in v2["rows"]] == [50.0]
    other = _call(server, "janus_feature_history", entity_id="OTHER", name="momentum", as_of=T_ISO)
    assert [row["value"] for row in other["rows"]] == [77.0]
    assert _call(server, "janus_feature_history", entity_id="ACME", name="momentum", as_of=T_ISO, version="v3")["error"]["code"] == "feature_history_not_found"
    cases = [
        (0, 2, [5.0, 4.0], 2, True), (2, 2, [3.0, 2.0], 2, True), (4, 2, [1.0], 1, False),
        (3, 2, [2.0, 1.0], 2, False), (0, 5, [5.0, 4.0, 3.0, 2.0, 1.0], 5, False),
        (5, 2, [], 0, False), (99, 2, [], 0, False),
    ]
    for offset, limit, expected, returned, has_more in cases:
        page = _call(server, "janus_feature_history", entity_id="ACME", name="momentum", as_of=T_ISO, limit=limit, offset=offset)
        assert [row["value"] for row in page["rows"]] == expected
        assert (page["limit"], page["offset"], page["returned"], page["has_more"]) == (limit, offset, returned, has_more)
    default = _call(server, "janus_feature_history", entity_id="ACME", name="momentum", as_of=T_ISO)
    bound = check_limit(None)
    assert (default["limit"], default["offset"], default["returned"], default["has_more"]) == (bound, 0, min(5, bound), 5 > bound)


@pytest.mark.parametrize(("kwargs", "code"), [
    ({"limit": 0}, "limit_out_of_range"), ({"limit": -1}, "limit_out_of_range"),
    ({"limit": 100001}, "limit_out_of_range"), ({"limit": True}, "limit_out_of_range"),
    ({"limit": "5"}, "limit_out_of_range"), ({"offset": -1}, "offset_out_of_range"),
    ({"offset": "1"}, "offset_out_of_range"), ({"offset": True}, "offset_out_of_range"),
])
def test_history_bounds_refuse_without_clamping(kwargs: dict, code: str) -> None:
    store = _history_store()
    service = JanusService(store, authorizer=_authorizer(store))
    with pytest.raises(InputBoundsError) as excinfo:
        service.feature_history("ACME", "momentum", T_ISO, **kwargs)
    assert excinfo.value.code == code
    if not isinstance(next(iter(kwargs.values())), (bool, str)):
        payload = _call(_server(store), "janus_feature_history", entity_id="ACME", name="momentum", as_of=T_ISO, **kwargs)
        assert payload["error"]["code"] == code


def test_history_bad_input_scope_and_hygiene() -> None:
    store = _history_store()
    service = JanusService(store, authorizer=_authorizer(store))
    for bad in ("not-a-time", "2026-02-24T00:00:00", "2026-02-24", None):
        with pytest.raises(FeatureToolError) as excinfo:
            service.feature_history("ACME", "momentum", bad)
        assert excinfo.value.code == "feature_input_invalid" and "as_of" in str(excinfo.value)
    for entity, name, version, label in [("", "momentum", "v1", "entity_id"), (123, "momentum", "v1", "entity_id"), ("ACME", "  ", "v1", "name"), ("ACME", 123, "v1", "name"), ("ACME", "momentum", "", "version")]:
        with pytest.raises(FeatureToolError) as excinfo:
            service.feature_history(entity, name, T_ISO, version=version)
        assert excinfo.value.code == "feature_input_invalid" and label in str(excinfo.value)
    mcp_bad = _call(_server(store), "janus_feature_history", entity_id="ACME", name="momentum", as_of="2026-02-24T00:00:00")
    assert mcp_bad["error"]["code"] == "feature_input_invalid" and "as_of" in mcp_bad["error"]["message"] and "/tmp" not in json.dumps(mcp_bad)
    empty = _call(_server(store), "janus_feature_history", entity_id="", name="momentum", as_of=T_ISO)
    assert empty["error"]["code"] == "feature_input_invalid" and "entity_id" in empty["error"]["message"]
    empty_name = _call(_server(store), "janus_feature_history", entity_id="ACME", name="", as_of=T_ISO)
    assert empty_name["error"]["code"] == "feature_input_invalid" and "name" in empty_name["error"]["message"]
    with pytest.raises(AuthorizationError) as excinfo:
        JanusService(store, authorizer=_authorizer(store, ["write"])).feature_history("ACME", "momentum", T_ISO)
    assert excinfo.value.code == "scope_denied"
    assert _call(_server(store, ["write"]), "janus_feature_history", entity_id="ACME", name="momentum", as_of=T_ISO)["error"]["code"] == "scope_denied"
    server = _server(store)
    for entity, name in (("/tmp/private/ACME", "momentum"), ("ACME", "/tmp/private/momentum")):
        payload = _call(server, "janus_feature_history", entity_id=entity, name=name, as_of=T_ISO)
        text = json.dumps(payload)
        assert payload["error"]["code"] == "feature_history_not_found" and "/tmp/private" not in text and "<path>" in payload["error"]["message"] and "Traceback" not in text
