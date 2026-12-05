"""The two row-list resources are pages that say so (#493).

``janus://theses`` and ``janus://forecasts`` used to serialise the whole table.
A resource URI takes no arguments, so the reader cannot ask for a page and — with
a bare JSON array — cannot tell a complete answer from a truncated one. These
tests pin the envelope the tools already use (``page_payload``) plus the ``uri``
the body belongs to, and the ``truncated``/``hint`` pair that makes the cut
visible without inventing a query parameter.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from janus.memory.models import Prediction, Thesis
from janus.memory.store import JanusStore

#: One fixed instant: nothing in these reads may depend on the wall clock.
CREATED = datetime(2026, 1, 1, tzinfo=timezone.utc)
LIMIT_ENV = "JANUS_MCP_DEFAULT_LIMIT"

#: The envelope of a page that fits, spelled out so a new field has to edit this.
SHORT_KEYS = {"rows", "limit", "returned", "has_more", "uri"}
#: A full page carries the two extra keys, and nothing else besides.
FULL_KEYS = SHORT_KEYS | {"truncated", "hint"}


def _theses(count: int) -> JanusStore:
    """``count`` theses whose ``created_at`` increases with the index."""

    store = JanusStore(":memory:")
    for index in range(count):
        store.insert_thesis(
            Thesis(
                id=f"thesis-{index:04d}",
                entity_id=f"E{index:04d}",
                horizon="1M",
                statement=f"thesis {index}",
                created_at=CREATED + timedelta(minutes=index),
                as_of=CREATED,
            )
        )
    return store


def _forecasts(count: int, thesis_id: str = "thesis-0000") -> JanusStore:
    store = _theses(1)
    for index in range(count):
        store.insert_prediction(
            Prediction(
                id=f"prediction-{index:04d}",
                thesis_id=thesis_id,
                target="direction",
                horizon="1M",
                probability=0.5,
                model_version="logit-v1",
                features_hash=f"features-{index}",
                created_at=CREATED + timedelta(minutes=index),
                as_of=CREATED,
            )
        )
    return store


def _server(store: JanusStore, scopes: list[str] | None = None):
    pytest.importorskip("mcp")
    from janus.mcp.auth import Authorizer, TokenRegistry
    from janus.mcp.server import build_server

    scopes = ["read"] if scopes is None else scopes
    registry = TokenRegistry.from_mapping(
        {
            "callers": [
                {"id": "reader", "token": "reader-token", "scopes": scopes},
            ]
        }
    )
    return build_server(
        store,
        authorizer=Authorizer(store, tokens=registry, caller_token="reader-token"),
    )


def _read_text(server, uri: str) -> str:
    contents = asyncio.run(server.read_resource(uri))
    return next(iter(contents)).content


def _read(server, uri: str) -> dict:
    return json.loads(_read_text(server, uri))


# --- AC1: both resources are bounded by the operator's default limit ---------


def test_a_long_thesis_list_is_cut_at_the_default_limit() -> None:
    payload = _read(_server(_theses(250)), "janus://theses")

    assert payload["limit"] == 200
    assert payload["returned"] == 200
    assert len(payload["rows"]) == 200
    assert payload["has_more"] is True
    assert payload["truncated"] is True
    assert payload["uri"] == "janus://theses"


def test_a_long_forecast_list_is_cut_at_the_default_limit() -> None:
    payload = _read(_server(_forecasts(250)), "janus://forecasts")

    assert payload["limit"] == 200
    assert payload["returned"] == 200
    assert payload["has_more"] is True
    assert payload["uri"] == "janus://forecasts"


def test_the_operator_limit_moves_the_resource_bound_too(monkeypatch) -> None:
    monkeypatch.setenv(LIMIT_ENV, "5")
    payload = _read(_server(_theses(10)), "janus://theses")

    assert payload["limit"] == 5
    assert payload["returned"] == 5
    assert payload["has_more"] is True


# --- AC2: the body says what it is -------------------------------------------


def test_a_short_page_carries_exactly_the_short_key_set() -> None:
    payload = _read(_server(_theses(3)), "janus://theses")

    assert set(payload) == SHORT_KEYS
    assert payload["returned"] == 3
    assert payload["has_more"] is False


def test_an_empty_store_is_a_page_of_zero() -> None:
    payload = _read(_server(JanusStore(":memory:")), "janus://theses")

    assert set(payload) == SHORT_KEYS
    assert payload["rows"] == []
    assert payload["returned"] == 0
    assert payload["has_more"] is False
    assert payload["limit"] == 200


def test_the_resource_uri_is_in_the_body() -> None:
    assert _read(_server(_theses(1)), "janus://theses")["uri"] == "janus://theses"
    assert _read(_server(_forecasts(1)), "janus://forecasts")["uri"] == "janus://forecasts"


# --- AC3: truncation is never silent -----------------------------------------


def test_a_full_page_carries_exactly_the_truncated_keys() -> None:
    payload = _read(_server(_theses(250)), "janus://theses")

    assert set(payload) == FULL_KEYS
    assert payload["truncated"] is True


@pytest.mark.parametrize(
    ("count", "uri", "tool"),
    [
        (250, "janus://theses", "janus_thesis_list"),
        (250, "janus://forecasts", "janus_forecast_list"),
    ],
)
def test_a_full_page_names_the_tool_that_continues_it(count, uri, tool) -> None:
    store = _theses(count) if uri == "janus://theses" else _forecasts(count)
    payload = _read(_server(store), uri)

    assert payload["hint"] == (
        f"call the {tool} tool with offset={payload['returned']} for the next page"
    )
    assert payload["returned"] == payload["limit"]


def test_an_exactly_full_table_is_not_a_proof_of_the_end() -> None:
    payload = _read(_server(_theses(200)), "janus://theses")

    assert payload["returned"] == 200
    assert payload["has_more"] is True
    assert payload["truncated"] is True


# --- AC4: the scope check still comes first ----------------------------------


def test_a_caller_without_the_resource_scope_gets_no_rows() -> None:
    from janus.mcp.auth import AuditLedger

    store = _theses(3)
    payload = _read(_server(store, scopes=["write"]), "janus://theses")

    assert payload["error"]["code"] == "scope_denied"
    assert "rows" not in payload

    rows = [row for row in AuditLedger(store).query() if row["tool"] == "janus://theses"]
    assert [row["code"] for row in rows] == ["scope_denied"]


# --- AC5: deterministic, in the store's own order -----------------------------


def test_two_identical_reads_are_byte_identical() -> None:
    server = _server(_theses(7))

    first = _read_text(server, "janus://theses")
    second = _read_text(server, "janus://theses")

    assert first == second


def test_rows_keep_the_store_order_newest_first() -> None:
    payload = _read(_server(_theses(5)), "janus://theses")

    assert [row["id"] for row in payload["rows"]] == [
        "thesis-0004",
        "thesis-0003",
        "thesis-0002",
        "thesis-0001",
        "thesis-0000",
    ]


# --- AC6: the docs describe the page, not "all rows" ------------------------


def test_docs_say_the_resources_are_first_pages() -> None:
    mcp_docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")
    table = mcp_docs[mcp_docs.index("## Resources") :]

    assert "| `janus://theses` | First page (bounded, `JANUS_MCP_DEFAULT_LIMIT`) |" in table
    assert "| `janus://forecasts` | First page (bounded, `JANUS_MCP_DEFAULT_LIMIT`) |" in table
    assert "`truncated`" in table
    assert "`hint`" in table
    assert "janus_thesis_list" in table
    assert "janus_forecast_list" in table


def test_threat_model_records_the_bounded_read_residual() -> None:
    threat_model = (Path("docs") / "SECURITY-THREAT-MODEL.md").read_text(encoding="utf-8")

    assert "a `read` caller still receives up to `default_limit` full records" in threat_model
