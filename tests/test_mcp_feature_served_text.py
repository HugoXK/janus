"""Served-text boundary for the feature catalog and read tools (#973).

The feature read surface (``janus_feature_catalog``, ``janus://features``,
``janus_feature_entry``, ``janus_feature_values``, ``janus_feature_history``)
serves stored catalog text and materialized vectors. These tests pin the MCP
boundary: format controls become visible U+FFFD, long fields are capped and
named in ``truncated_fields``, each response or page carries
``provenance: stored``, and ordinary payloads, clocks, hashes and pagination
survive unchanged.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from janus.analysis.feature_catalog import FeatureCatalog
from janus.analysis.feature_store import FeatureStore
from janus.mcp.auth import Authorizer, TokenRegistry
from janus.mcp.compat import SDK_QUERY_TEMPLATES
from janus.mcp.server import build_server
from janus.mcp.service import JanusService
from janus.mcp.text import MAX_SERVED_FIELD_CHARS, TRUNCATION_SUFFIX
from janus.memory.store import JanusStore

T = datetime(2026, 2, 24, tzinfo=timezone.utc)
T_ISO = T.isoformat()
EARLY = T - timedelta(days=10)
MAT = T - timedelta(hours=1)
SOURCE = {"source": "tiingo:prices", "as_of": "2026-02-20T00:00:00+00:00"}


def _authorizer(store: JanusStore) -> Authorizer:
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "caller", "token": "caller-token", "scopes": ["read"]}]}
    )
    return Authorizer(store, tokens=registry, caller_token="caller-token")


def _service(store: JanusStore) -> JanusService:
    return JanusService(store, authorizer=_authorizer(store))


def _server(store: JanusStore):
    return build_server(store, authorizer=_authorizer(store))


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


def test_catalog_scrubs_caps_and_marks_entries_and_resource() -> None:
    store = JanusStore(":memory:")
    long_note = "n" * (MAX_SERVED_FIELD_CHARS + 7)
    FeatureCatalog(store).record(
        "momentum",
        "v1",
        description="Momentum\u202e 20d",
        owner="quant\u200b-research",
        lineage=[{"source": "tiingo\u202e:prices", "note": long_note}],
        freshness_slo_seconds=86400,
        recorded_at=EARLY,
    )
    raw = FeatureCatalog(store).catalog(T)
    payload = _service(store).feature_catalog(T_ISO)

    assert payload["provenance"] == "stored"
    entry = payload["entries"][0]
    assert entry["description"] == "Momentum\ufffd 20d"
    assert entry["owner"] == "quant\ufffd-research"
    assert entry["lineage"][0]["source"] == "tiingo\ufffd:prices"
    assert entry["lineage"][0]["note"].startswith("n" * MAX_SERVED_FIELD_CHARS + "… [truncated ")
    assert entry["lineage"][0]["note"].endswith(
        TRUNCATION_SUFFIX.format(dropped=len(long_note) - MAX_SERVED_FIELD_CHARS)
    )
    assert payload["truncated_fields"] == ["entries.0.lineage.0.note"]
    assert "\u202e" not in json.dumps(payload) and "\u200b" not in json.dumps(payload)
    # Clocks, hidden count and hash survive the shaping layer.
    assert payload["as_of"] == T_ISO
    assert payload["hidden"] == 0
    assert payload["catalog_hash"] == raw["catalog_hash"]
    assert set(payload) == {
        "as_of", "entries", "hidden", "catalog_hash", "provenance", "truncated_fields",
    }

    # The resource runs the same serviced read and serves the shaped payload.
    if SDK_QUERY_TEMPLATES:
        resource = _read(_server(store), f"janus://features?as_of={T_ISO}")
        assert resource == payload
    else:
        resource = _read(_server(store), "janus://features")
        assert resource["entries"] == payload["entries"]
        assert resource["provenance"] == "stored"

    # Stored bytes stay raw.
    stored = FeatureCatalog(store).catalog(T)["entries"][0]
    assert stored["description"] == "Momentum\u202e 20d"
    assert stored["owner"] == "quant\u200b-research"
    assert stored["lineage"][0]["note"] == long_note


def test_entry_scrubs_caps_and_marks_description_and_owner() -> None:
    store = JanusStore(":memory:")
    long_desc = "Momentum\u202e " + "d" * (MAX_SERVED_FIELD_CHARS + 3)
    FeatureCatalog(store).record(
        "momentum",
        "v1",
        description=long_desc,
        owner="quant\u200b-research",
        lineage=[dict(SOURCE)],
        freshness_slo_seconds=86400,
        recorded_at=EARLY,
    )
    raw = FeatureCatalog(store).show("momentum", T)
    payload = _call(_server(store), "janus_feature_entry", name="momentum", as_of=T_ISO)

    assert payload["provenance"] == "stored"
    assert payload["owner"] == "quant\ufffd-research"
    assert payload["description"].startswith("Momentum\ufffd ")
    assert "\u202e" not in payload["description"]
    assert len(payload["description"]) > MAX_SERVED_FIELD_CHARS
    assert payload["description"].endswith(
        TRUNCATION_SUFFIX.format(dropped=len(long_desc) - MAX_SERVED_FIELD_CHARS)
    )
    assert payload["truncated_fields"] == ["description"]
    assert set(payload) == {
        "name", "version", "description", "owner", "lineage",
        "freshness_slo_seconds", "deprecated_at", "recorded_at",
        "last_computed_at", "age_seconds", "stale", "provenance",
        "truncated_fields",
    }
    assert payload["recorded_at"] == raw["recorded_at"] == EARLY.isoformat()
    assert payload["lineage"] == raw["lineage"]

    stored = FeatureCatalog(store).show("momentum", T)
    assert stored["description"] == long_desc
    assert stored["owner"] == "quant\u200b-research"


def test_values_scrubs_caps_and_marks_snapshot_fields() -> None:
    store = JanusStore(":memory:")
    long_value = "safe\u200b " + "z" * (MAX_SERVED_FIELD_CHARS + 11)
    FeatureStore(store).materialize(
        "ACME", MAT, {"momentum": 0.5, "note": long_value}, source_hash="src\u202e-sha"
    )
    raw = FeatureStore(store).snapshot("ACME", T)
    payload = _call(_server(store), "janus_feature_values", entity_id="ACME", as_of=T_ISO)

    assert payload["provenance"] == "stored"
    # Numeric feature values are untouched.
    assert payload["features"]["momentum"] == 0.5
    assert payload["features"]["note"].startswith("safe\ufffd ")
    assert "\u200b" not in payload["features"]["note"]
    assert len(payload["features"]["note"]) > MAX_SERVED_FIELD_CHARS
    assert payload["features"]["note"].endswith(
        TRUNCATION_SUFFIX.format(dropped=len(long_value) - MAX_SERVED_FIELD_CHARS)
    )
    assert payload["source_hash"] == "src\ufffd-sha"
    assert payload["truncated_fields"] == ["features.note"]
    assert payload["as_of"] == raw["as_of"]
    assert payload["features_hash"] == raw["features_hash"]
    assert payload["version"] == "v1"
    assert set(payload) == {
        "as_of", "version", "features", "features_hash", "source_hash",
        "provenance", "truncated_fields",
    }

    stored = FeatureStore(store).snapshot("ACME", T)
    assert stored["features"]["note"] == long_value
    assert stored["source_hash"] == "src\u202e-sha"


def test_history_scrubs_caps_and_marks_rows_preserving_pagination_and_clocks() -> None:
    store = JanusStore(":memory:")
    rows_at = [T - timedelta(days=4 - index) for index in range(3)]
    long_newest = "note\u202e " + "h" * (MAX_SERVED_FIELD_CHARS + 5)
    for at, value in zip(rows_at, ["safe", "plain", long_newest]):
        FeatureStore(store).materialize(
            "ACME", at, {"note": value}, source_hash=f"src-{at.day}"
        )
    raw = FeatureStore(store).history("ACME", "note", as_of=T, limit=3)

    server = _server(store)
    page1 = _call(
        server, "janus_feature_history", entity_id="ACME", name="note",
        as_of=T_ISO, limit=2, offset=0,
    )

    assert page1["provenance"] == "stored"
    assert (page1["limit"], page1["offset"], page1["returned"], page1["has_more"]) == (2, 0, 2, True)
    assert page1["requested_as_of"] == T_ISO
    assert [row["as_of"] for row in page1["rows"]] == [raw[0]["as_of"], raw[1]["as_of"]]
    assert [row["computed_at"] for row in page1["rows"]] == [
        raw[0]["computed_at"], raw[1]["computed_at"],
    ]
    assert [row["source_hash"] for row in page1["rows"]] == [
        raw[0]["source_hash"], raw[1]["source_hash"],
    ]
    top = page1["rows"][0]
    assert top["value"].startswith("note\ufffd ")
    assert "\u202e" not in top["value"]
    assert len(top["value"]) > MAX_SERVED_FIELD_CHARS
    assert top["value"].endswith(
        TRUNCATION_SUFFIX.format(dropped=len(long_newest) - MAX_SERVED_FIELD_CHARS)
    )
    assert page1["truncated_fields"] == ["rows.0.value"]
    assert page1["rows"][1]["value"] == "plain"

    page2 = _call(
        server, "janus_feature_history", entity_id="ACME", name="note",
        as_of=T_ISO, limit=2, offset=2,
    )
    assert (page2["limit"], page2["offset"], page2["returned"], page2["has_more"]) == (2, 2, 1, False)
    assert page2["provenance"] == "stored" and "truncated_fields" not in page2
    assert page2["rows"][0]["value"] == "safe"

    stored = FeatureStore(store).history("ACME", "note", as_of=T, limit=3)[0]
    assert stored["value"] == long_newest


def test_ordinary_payloads_are_unchanged_apart_from_provenance() -> None:
    store = JanusStore(":memory:")
    catalog = FeatureCatalog(store)
    catalog.record(
        "momentum",
        "v1",
        description="Momentum 20d",
        owner="quant-research",
        lineage=[dict(SOURCE)],
        freshness_slo_seconds=86400,
        recorded_at=EARLY,
    )
    FeatureStore(store).materialize("ACME", MAT, {"momentum": 0.5}, source_hash="src-0")

    server = _server(store)

    catalog_payload = _call(server, "janus_feature_catalog", as_of=T_ISO)
    assert catalog_payload == {**catalog.catalog(T), "provenance": "stored"}

    entry_payload = _call(server, "janus_feature_entry", name="momentum", as_of=T_ISO)
    assert entry_payload == {**catalog.show("momentum", T), "provenance": "stored"}

    snapshot = FeatureStore(store).snapshot("ACME", T)
    values_payload = _call(server, "janus_feature_values", entity_id="ACME", as_of=T_ISO)
    assert values_payload == {
        "as_of": snapshot["as_of"],
        "version": "v1",
        "features": snapshot["features"],
        "features_hash": snapshot["features_hash"],
        "source_hash": snapshot["source_hash"],
        "provenance": "stored",
    }

    history_payload = _call(
        server, "janus_feature_history", entity_id="ACME", name="momentum",
        as_of=T_ISO, limit=1,
    )
    rows = FeatureStore(store).history("ACME", "momentum", as_of=T, limit=1)
    assert history_payload == {
        "entity_id": "ACME",
        "requested_as_of": T_ISO,
        "name": "momentum",
        "version": "v1",
        "rows": rows,
        "limit": 1,
        "offset": 0,
        "returned": 1,
        "has_more": False,
        "provenance": "stored",
    }
