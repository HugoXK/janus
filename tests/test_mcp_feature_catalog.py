"""MCP feature catalog (#910): tool, resource and the CLI share one payload.

The catalog read surface was CLI-only; this pins the MCP half: one
``janus_feature_catalog`` tool with a required timezone-aware ``as_of`` and one
``janus://features`` resource returning the same bytes as
``janus features catalog --as-of <T> --json``.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.feature_catalog import FeatureCatalog
from janus.cli import app
from janus.mcp.auth import Authorizer, AuthorizationError, TokenRegistry
from janus.mcp.compat import SDK_QUERY_TEMPLATES
from janus.mcp.server import build_server
from janus.mcp.service import JanusService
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


def _call(server, name: str, **arguments):
    result = asyncio.run(server.call_tool(name, arguments))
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
    recorded_at: datetime,
    owner: str = "quant-research",
) -> str:
    return catalog.record(
        name,
        "v1",
        description=f"{name} description",
        owner=owner,
        lineage=[dict(SOURCE)],
        freshness_slo_seconds=86400,
        recorded_at=recorded_at,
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
    assert set(payload) == {"as_of", "entries", "hidden", "catalog_hash"}
    assert json.dumps(payload, indent=2, sort_keys=True) == cli_text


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
