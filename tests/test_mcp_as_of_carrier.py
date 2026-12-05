"""#529-#534: the MCP read surface answers at a cut, not at the wall clock.

One carrier, one test module: every read surface the six cards name is pinned
against the same fixtures, so "the cut was accepted" and "the cut was used" are
two different assertions. The boundary rules are the ones the CLI already
applies (#524 for provenance) and docs/BRIEF.md already names (#509 for the
thesis list): ``published_at <= as_of`` and ``as_of <= cut`` *and*
``created_at <= cut``.

A default read (no ``as_of``) must stay byte-identical: that is what the older
modules in this directory assert without knowing about the cut.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from janus.mcp.auth import Authorizer, TokenRegistry
from janus.mcp.server import build_server
from janus.mcp.service import JanusService
from janus.memory.models import Thesis
from janus.memory.store import JanusStore

#: One fixed instant: nothing here may depend on the wall clock.
T = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)


def _iso(stamp: datetime) -> str:
    return stamp.isoformat()


def _authorizer(store: JanusStore) -> Authorizer:
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "reader", "token": "reader-token", "scopes": ["read"]}]}
    )
    return Authorizer(store, tokens=registry, caller_token="reader-token")


def _service(store: JanusStore) -> JanusService:
    return JanusService(store, authorizer=_authorizer(store))


def _server(store: JanusStore):
    pytest.importorskip("mcp")
    return build_server(store, authorizer=_authorizer(store))


def _call(server, name: str, **arguments):
    """Call one tool, unwrapping FastMCP's ``result`` envelope for a bare dict."""

    result = asyncio.run(server.call_tool(name, arguments))
    assert not result.is_error, result
    payload = result.structured_content
    return payload["result"] if set(payload) == {"result"} else payload


def _thesis(
    store: JanusStore,
    thesis_id: str,
    *,
    as_of: datetime,
    created_at: datetime,
    entity_id: str = "ACME",
) -> None:
    store.insert_thesis(
        Thesis(
            id=thesis_id,
            entity_id=entity_id,
            horizon="1M",
            statement=f"{thesis_id} statement",
            created_at=created_at,
            as_of=as_of,
        )
    )


# --- #529: the thesis list answers at a cut and filters before the page ------


def test_a_thesis_written_later_is_invisible_at_an_earlier_cut() -> None:
    """The #509 leak fixture, both directions: ``as_of`` and ``created_at`` decide."""

    store = JanusStore(":memory:")
    _thesis(store, "early-cut", as_of=T - HOUR, created_at=T)
    server = _server(store)

    before = _call(server, "janus_thesis_list", as_of=_iso(T - 30 * MINUTE))
    after = _call(server, "janus_thesis_list", as_of=_iso(T + HOUR))

    assert [row["id"] for row in before["rows"]] == []
    assert [row["id"] for row in after["rows"]] == ["early-cut"]


def test_the_thesis_page_is_cut_before_it_is_paged() -> None:
    """A full page of later-written rows must not make ``has_more`` lie (#492)."""

    store = JanusStore(":memory:")
    _thesis(store, "visible", as_of=T - 2 * HOUR, created_at=T - 2 * HOUR)
    _thesis(store, "future-a", as_of=T + HOUR, created_at=T)
    _thesis(store, "future-b", as_of=T + HOUR, created_at=T)

    payload = _call(_server(store), "janus_thesis_list", as_of=_iso(T), limit=2)

    assert [row["id"] for row in payload["rows"]] == ["visible"]
    assert payload["has_more"] is False


def test_the_page_offset_is_applied_after_the_cut() -> None:
    store = JanusStore(":memory:")
    _thesis(store, "one", as_of=T - 2 * HOUR, created_at=T - 2 * HOUR)
    _thesis(store, "two", as_of=T - HOUR, created_at=T - HOUR)
    _thesis(store, "future", as_of=T + HOUR, created_at=T)
    server = _server(store)

    first = _call(server, "janus_thesis_list", as_of=_iso(T), limit=1)
    second = _call(server, "janus_thesis_list", as_of=_iso(T), limit=1, offset=1)
    past_the_cut = _call(server, "janus_thesis_list", as_of=_iso(T), limit=1, offset=2)

    assert [row["id"] for row in first["rows"]] == ["two"]
    assert first["has_more"] is True
    assert [row["id"] for row in second["rows"]] == ["one"]
    # Offset counts rows the cut can see: a pre-filter offset would have
    # reached the invisible "future" row here.
    assert past_the_cut["rows"] == []
    assert past_the_cut["has_more"] is False


def test_the_requested_cut_is_echoed_only_when_it_was_given() -> None:
    store = JanusStore(":memory:")
    _thesis(store, "one", as_of=T, created_at=T)
    server = _server(store)

    default = _call(server, "janus_thesis_list")
    requested = _call(server, "janus_thesis_list", as_of=_iso(T))

    assert "requested_as_of" not in default
    assert set(default) == {"rows", "limit", "offset", "returned", "has_more"}
    assert requested["requested_as_of"] == "2026-06-01T12:00:00+00:00"
    assert requested["requested_as_of"] != default.get("requested_as_of")


@pytest.mark.parametrize("bad", ["2026-06-01T12:00:00", "yesterday"])
def test_a_bad_cut_is_refused_by_name(bad: str) -> None:
    store = JanusStore(":memory:")
    payload = _call(_server(store), "janus_thesis_list", as_of=bad)

    assert "as_of" in payload["error"]["message"]


def test_the_service_filters_before_the_page_too() -> None:
    """A caller that reaches ``JanusService`` directly gets the same page."""

    store = JanusStore(":memory:")
    _thesis(store, "visible", as_of=T - 2 * HOUR, created_at=T - 2 * HOUR)
    _thesis(store, "future", as_of=T + HOUR, created_at=T)

    rows = _service(store).list_theses(as_of=_iso(T), limit=2)

    assert [row["id"] for row in rows] == ["visible"]


def test_docs_mark_the_thesis_list_optional_and_say_the_default_is_now() -> None:
    docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")

    assert "| `janus_thesis_list` | `optional` |" in docs
    assert "A tool declared `optional` accepts `as_of`" in docs
