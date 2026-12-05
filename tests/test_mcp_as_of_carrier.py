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
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from janus.mcp.auth import Authorizer, TokenRegistry
from janus.mcp.compat import SDK_QUERY_TEMPLATES
from janus.mcp.server import build_server
from janus.mcp.service import JanusService
from janus.memory.entities import Entity, EntityGraph
from janus.forecast.ledger import PredictionLedger
from janus.memory.models import Observation, ObservationKind, Prediction, Thesis
from janus.memory.spans import SourceSpan, SpanStore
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
    if payload is None:
        # A tool declared ``-> Any`` has no output schema, so FastMCP hands the
        # JSON back as text rather than structured content.
        return json.loads(result.content[0].text)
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


def test_one_thesis_read_at_a_cut_records_one_audit_row() -> None:
    """#538 R1 finding 2: the allowed row is per read, not per scope check."""

    from janus.mcp.auth import AuditLedger

    store = JanusStore(":memory:")
    _thesis(store, "one", as_of=T - HOUR, created_at=T - HOUR)

    _service(store).list_theses(limit=5, as_of=_iso(T))

    rows = AuditLedger(store).query()
    assert [(row["tool"], row["decision"]) for row in rows] == [
        ("janus_thesis_list", "allowed")
    ]


def test_the_cut_is_compared_by_the_store_before_the_page() -> None:
    """#538 R1 finding 3: ``WHERE`` has to precede ``LIMIT``, not follow a read.

    Three theses were written after the cut (invisible) and carry a newer
    ``created_at`` than the three the cut can see. A page that sliced first and
    filtered afterwards would return the future rows — or, once filtered, an
    empty page while ``has_more`` claimed one.
    """

    store = JanusStore(":memory:")
    for index in range(3):
        _thesis(
            store,
            f"visible-{index}",
            as_of=T - 2 * HOUR,
            created_at=T - 2 * HOUR + timedelta(minutes=index),
        )
    for index in range(3):
        _thesis(
            store,
            f"future-{index}",
            as_of=T - 2 * HOUR,
            created_at=T + HOUR + timedelta(minutes=index),
        )

    page = store.list_theses(limit=2, as_of=T)

    assert [thesis.id for thesis in page] == ["visible-2", "visible-1"]


def test_the_service_hands_the_cut_to_the_store_statement(monkeypatch) -> None:
    """The page must not be a full read filtered in Python (#538 R1 finding 3)."""

    store = JanusStore(":memory:")
    _thesis(store, "one", as_of=T - HOUR, created_at=T - HOUR)
    seen: list[dict[str, object]] = []
    real = store.list_theses

    def spy(**kwargs: object):
        seen.append(kwargs)
        return real(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "list_theses", spy)

    _service(store).list_theses(limit=2, as_of=_iso(T))

    assert len(seen) == 1
    assert seen[0]["as_of"] is not None
    assert seen[0]["limit"] == 2


def test_docs_mark_the_thesis_list_optional_and_say_the_default_is_now() -> None:
    docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")

    assert "| `janus_thesis_list` | `optional` |" in docs
    assert "A tool declared `optional` accepts `as_of`" in docs


# --- #530: the theses and forecasts resources take the cut in the URI --------


def _prediction(
    store: JanusStore,
    prediction_id: str,
    *,
    as_of: datetime,
    created_at: datetime,
    thesis_id: str = "thesis-0000",
) -> None:
    store.insert_prediction(
        Prediction(
            id=prediction_id,
            thesis_id=thesis_id,
            target="direction",
            horizon="1M",
            probability=0.5,
            model_version="logit-v1",
            features_hash=f"features-{prediction_id}",
            created_at=created_at,
            as_of=as_of,
        )
    )


def _read_text(server, uri: str) -> str:
    contents = asyncio.run(server.read_resource(uri))
    return next(iter(contents)).content


def _read(server, uri: str) -> dict:
    return json.loads(_read_text(server, uri))


def _z(stamp: datetime) -> str:
    return stamp.isoformat().replace("+00:00", "Z")


def _query_templates_only() -> None:
    if not SDK_QUERY_TEMPLATES:
        pytest.skip("mcp 1.x: no query templates; this is the 2.x read")


def _no_query_templates_only() -> None:
    if SDK_QUERY_TEMPLATES:
        pytest.skip("mcp 2.x: query templates exist; this is the 1.x read")


def test_the_theses_resource_takes_the_cut_in_the_uri() -> None:
    _query_templates_only()
    store = JanusStore(":memory:")
    _thesis(store, "visible", as_of=T - HOUR, created_at=T - HOUR)
    _thesis(store, "future", as_of=T + HOUR, created_at=T)
    server = _server(store)

    payload = _read(server, f"janus://theses?as_of={_z(T)}")
    tool = _call(server, "janus_thesis_list", as_of=_iso(T))

    assert [row["id"] for row in payload["rows"]] == ["visible"]
    assert [row["id"] for row in payload["rows"]] == [
        row["id"] for row in tool["rows"]
    ]
    assert payload["uri"] == "janus://theses"
    assert payload["requested_as_of"] == _iso(T)


def test_the_forecasts_resource_takes_the_cut_in_the_uri() -> None:
    _query_templates_only()
    store = JanusStore(":memory:")
    _thesis(store, "thesis-0000", as_of=T - 2 * HOUR, created_at=T - 2 * HOUR)
    _prediction(store, "visible", as_of=T - HOUR, created_at=T - HOUR)
    _prediction(store, "future", as_of=T + HOUR, created_at=T)
    server = _server(store)

    payload = _read(server, f"janus://forecasts?as_of={_z(T)}")
    tool = _call(server, "janus_forecast_list", as_of=_iso(T))

    assert [row["id"] for row in payload["rows"]] == ["visible"]
    assert [row["id"] for row in payload["rows"]] == [
        row["id"] for row in tool["rows"]
    ]
    assert payload["requested_as_of"] == _iso(T)


def test_a_bare_resource_read_stays_the_old_payload() -> None:
    _query_templates_only()
    store = JanusStore(":memory:")
    _thesis(store, "one", as_of=T, created_at=T)
    server = _server(store)

    payload = _read(server, "janus://theses")

    assert set(payload) == {"rows", "limit", "returned", "has_more", "uri"}
    assert "requested_as_of" not in payload
    assert [row["id"] for row in payload["rows"]] == ["one"]


@pytest.mark.parametrize("bad", ["2026-06-01T12:00:00", "yesterday"])
def test_a_bad_resource_cut_is_refused_by_name(bad: str) -> None:
    _query_templates_only()
    payload = _read(_server(JanusStore(":memory:")), f"janus://theses?as_of={bad}")

    assert "as_of" in payload["error"]["message"]


def test_the_resource_filters_before_it_pages() -> None:
    """250 later theses must not push the 3 visible ones out of the first page."""

    _query_templates_only()
    store = JanusStore(":memory:")
    for index in range(3):
        _thesis(
            store,
            f"visible-{index}",
            as_of=T - timedelta(days=1 + index),
            created_at=T - timedelta(days=1 + index),
        )
    for index in range(220):
        _thesis(store, f"future-{index}", as_of=T + HOUR, created_at=T)

    payload = _read(_server(store), f"janus://theses?as_of={_z(T)}")

    assert payload["returned"] == 3
    assert payload["has_more"] is False
    assert {row["id"] for row in payload["rows"]} == {
        "visible-0",
        "visible-1",
        "visible-2",
    }


def test_the_legacy_registration_does_not_answer_a_query() -> None:
    """1.x has no query templates: the bare URI stays, a query must not match."""

    _no_query_templates_only()
    store = JanusStore(":memory:")
    _thesis(store, "one", as_of=T, created_at=T)
    server = _server(store)

    with pytest.raises(Exception) as caught:
        asyncio.run(server.read_resource(f"janus://theses?as_of={_z(T)}"))
    assert "unknown" in str(caught.value).lower()


def test_docs_list_the_query_templates_for_both_row_lists() -> None:
    docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")
    table = docs[docs.index("## Resources") :]

    assert "`janus://theses{?as_of}`" in table
    assert "`janus://forecasts{?as_of}`" in table
    assert "1.x" in table


# --- #531: the entity list names only entities the cut could see -------------


def _entity_with_observation(
    store: JanusStore, entity_id: str, published_at: datetime
) -> None:
    EntityGraph(store).upsert(Entity(id=entity_id, name=entity_id.title()))
    store.insert_observation(
        Observation(
            id=f"obs-{entity_id}",
            entity_id=entity_id,
            kind=ObservationKind.news,
            source="rss",
            published_at=published_at,
            value={"headline": f"{entity_id} news"},
            raw_hash=f"hash-{entity_id}",
            raw_uri=f"https://example.com/{entity_id}",
        )
    )


def test_the_entity_list_is_cut_at_the_cut() -> None:
    store = JanusStore(":memory:")
    _entity_with_observation(store, "alpha", T - 10 * MINUTE)
    _entity_with_observation(store, "beta", T + 10 * MINUTE)
    server = _server(store)

    early = _call(server, "janus_entity_list", as_of=_iso(T))
    late = _call(server, "janus_entity_list", as_of=_iso(T + 20 * MINUTE))

    assert [row["id"] for row in early["rows"]] == ["alpha"]
    assert early["requested_as_of"] == _iso(T)
    assert [row["id"] for row in late["rows"]] == ["alpha", "beta"]


def test_the_entity_page_is_cut_before_it_is_paged() -> None:
    store = JanusStore(":memory:")
    _entity_with_observation(store, "a-visible", T - 10 * MINUTE)
    _entity_with_observation(store, "b-future", T + 10 * MINUTE)
    _entity_with_observation(store, "c-future", T + 20 * MINUTE)

    payload = _call(_server(store), "janus_entity_list", as_of=_iso(T), limit=2)

    assert [row["id"] for row in payload["rows"]] == ["a-visible"]
    assert payload["has_more"] is False


def _observation_without_entity(
    store: JanusStore, entity_id: str, published_at: datetime
) -> None:
    store.insert_observation(
        Observation(
            id=f"obs-{entity_id}",
            entity_id=entity_id,
            kind=ObservationKind.news,
            source="rss",
            published_at=published_at,
            value={"headline": f"{entity_id} news"},
            raw_hash=f"hash-{entity_id}",
            raw_uri=f"https://example.com/{entity_id}",
        )
    )


def test_a_dangling_observation_id_does_not_shorten_the_cut_page() -> None:
    """#538 R1 B1: an id with observations but no entity row ate a page slot.

    Observations carry no foreign key and ``import_snapshot`` imports them
    without entities, so ``aaa`` is reachable: the cut named both ids, the page
    spent its bound on ``aaa``, dropped it, and returned an empty page while
    ``has_more`` said there was nothing behind it.
    """

    store = JanusStore(":memory:")
    _observation_without_entity(store, "aaa", T - 10 * MINUTE)
    _entity_with_observation(store, "bbb", T - 10 * MINUTE)
    server = _server(store)

    one = _call(server, "janus_entity_list", as_of=_iso(T), limit=1)
    two = _call(server, "janus_entity_list", as_of=_iso(T), limit=2)

    assert [row["id"] for row in one["rows"]] == ["bbb"]
    assert (one["returned"], one["has_more"]) == (1, False)
    assert [row["id"] for row in two["rows"]] == ["bbb"]
    assert (two["returned"], two["has_more"]) == (1, False)


def test_the_cut_page_names_a_next_page_only_when_one_exists() -> None:
    """A full page is not evidence of a next page past the last visible row."""

    store = JanusStore(":memory:")
    for index, entity_id in enumerate(["aaa", "bbb", "ccc"]):
        _entity_with_observation(
            store, entity_id, T - 10 * MINUTE - timedelta(minutes=index)
        )
    server = _server(store)

    first = _call(server, "janus_entity_list", as_of=_iso(T), limit=2)
    last = _call(server, "janus_entity_list", as_of=_iso(T), offset=1, limit=2)

    assert [row["id"] for row in first["rows"]] == ["aaa", "bbb"]
    assert first["has_more"] is True
    assert [row["id"] for row in last["rows"]] == ["bbb", "ccc"]
    assert last["has_more"] is False


def test_the_entities_resource_takes_the_cut_in_the_uri() -> None:
    _query_templates_only()
    store = JanusStore(":memory:")
    _entity_with_observation(store, "alpha", T - 10 * MINUTE)
    _entity_with_observation(store, "beta", T + 10 * MINUTE)
    server = _server(store)

    payload = _read(server, f"janus://entities?as_of={_z(T)}")

    assert [row["id"] for row in payload["entities"]] == ["alpha"]
    assert payload["requested_as_of"] == _iso(T)


def test_a_bare_entities_read_stays_the_old_list() -> None:
    _query_templates_only()
    store = JanusStore(":memory:")
    _entity_with_observation(store, "alpha", T - 10 * MINUTE)
    payload = _read(_server(store), "janus://entities")

    assert isinstance(payload, list)
    assert [row["id"] for row in payload] == ["alpha"]


def test_the_entities_resource_refuses_a_bad_cut() -> None:
    _query_templates_only()
    payload = _read(_server(JanusStore(":memory:")), f"janus://entities?as_of={_z(T)}".replace("Z", ""))

    assert "as_of" in payload["error"]["message"]


def test_the_default_entity_read_is_unchanged() -> None:
    store = JanusStore(":memory:")
    _entity_with_observation(store, "alpha", T - 10 * MINUTE)
    payload = _call(_server(store), "janus_entity_list")

    assert set(payload) == {"rows", "limit", "offset", "returned", "has_more"}
    assert [row["id"] for row in payload["rows"]] == ["alpha"]


def test_docs_mark_the_entity_list_optional_and_the_resource_templated() -> None:
    docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")

    assert "| `janus_entity_list` | `optional` |" in docs
    assert "`janus://entities{?as_of}`" in docs[docs.index("## Resources") :]


# --- #532: a source span may not surface evidence the cut could not see ------


def _observation_with_span(
    store: JanusStore,
    observation_id: str = "news-1",
    *,
    published_at: datetime = T,
) -> None:
    observation = Observation(
        id=observation_id,
        entity_id="ACME",
        kind=ObservationKind.news,
        source="rss",
        published_at=published_at,
        value={"headline": "ACME wins"},
        raw_hash=f"hash-{observation_id}",
        raw_uri=f"https://example.com/{observation_id}",
    )
    store.insert_observation(observation)
    SpanStore(store).add(
        SourceSpan(
            id=f"span-{observation_id}",
            observation_id=observation_id,
            blob_hash=observation.raw_hash,
            locator="p1",
            excerpt="ACME wins",
        )
    )


def test_a_span_is_readable_at_or_after_its_publication() -> None:
    store = JanusStore(":memory:")
    _observation_with_span(store, published_at=T)
    server = _server(store)

    at_cut = _call(server, "janus_source_spans", observation_id="news-1", as_of=_iso(T))
    later = _call(
        server, "janus_source_spans", observation_id="news-1", as_of=_iso(T + HOUR)
    )

    assert at_cut["requested_as_of"] == _iso(T)
    assert [span["id"] for span in at_cut["spans"]] == ["span-news-1"]
    assert [span["id"] for span in later["spans"]] == ["span-news-1"]


def test_a_span_of_a_later_observation_is_refused_at_an_earlier_cut() -> None:
    store = JanusStore(":memory:")
    _observation_with_span(store, published_at=T)
    payload = _call(
        _server(store),
        "janus_source_spans",
        observation_id="news-1",
        as_of=_iso(T - MINUTE),
    )

    assert payload["error"]["code"] == "observation_not_visible_at_cut"
    message = payload["error"]["message"]
    assert "news-1" in message
    assert "published" in message
    assert "as_of" in message


def test_the_default_spans_read_is_still_the_plain_list() -> None:
    store = JanusStore(":memory:")
    _observation_with_span(store)
    server = _server(store)

    payload = _call(server, "janus_source_spans", observation_id="news-1")

    assert isinstance(payload, list)
    assert [span["id"] for span in payload] == ["span-news-1"]


def test_an_unknown_observation_is_still_an_empty_read() -> None:
    """The anchor already moved: today an unknown id returns no spans, not an error.

    With a cut the answer is the same empty read, wrapped so it can name the
    cut; the card's "not-found error" premise was never true of this tool.
    """

    payload = _call(
        _server(JanusStore(":memory:")),
        "janus_source_spans",
        observation_id="missing",
        as_of=_iso(T),
    )

    assert "error" not in payload
    assert payload["spans"] == []
    assert payload["requested_as_of"] == _iso(T)


@pytest.mark.parametrize("bad", ["2026-06-01T12:00:00", "yesterday"])
def test_a_bad_spans_cut_is_refused_by_name(bad: str) -> None:
    store = JanusStore(":memory:")
    payload = _call(
        _server(store), "janus_source_spans", observation_id="news-1", as_of=bad
    )

    assert "as_of" in payload["error"]["message"]


def test_docs_mark_source_spans_optional() -> None:
    docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")

    assert "| `janus_source_spans` | `optional` |" in docs
    assert "spans of an observation published after" in docs


# --- #533: a citation may not quote evidence published after the cut ---------


def test_a_citation_at_the_publication_instant_is_allowed() -> None:
    store = JanusStore(":memory:")
    _observation_with_span(store, published_at=T)
    payload = _call(
        _server(store), "janus_source_citation", observation_id="news-1", as_of=_iso(T)
    )

    assert payload["observation_id"] == "news-1"
    assert payload["published_at"] == _iso(T)
    assert payload["requested_as_of"] == _iso(T)


def test_a_citation_of_later_evidence_is_refused_by_name() -> None:
    store = JanusStore(":memory:")
    _observation_with_span(store, published_at=T)
    payload = _call(
        _server(store),
        "janus_source_citation",
        observation_id="news-1",
        as_of=_iso(T - MINUTE),
    )

    assert payload["error"]["code"] == "evidence_published_after_cut"
    message = payload["error"]["message"]
    assert "news-1" in message
    assert _iso(T) in message
    assert "as_of" in message


def test_the_default_citation_is_unchanged() -> None:
    store = JanusStore(":memory:")
    _observation_with_span(store)
    server = _server(store)

    payload = _call(server, "janus_source_citation", observation_id="news-1")
    direct = _service(store).source_citation("news-1")

    assert payload == direct
    assert "requested_as_of" not in payload


def test_an_unknown_citation_target_keeps_its_old_error() -> None:
    store = JanusStore(":memory:")
    _observation_with_span(store)
    server = _server(store)

    observation = _call(
        server, "janus_source_citation", observation_id="missing", as_of=_iso(T)
    )
    span = _call(
        server,
        "janus_source_citation",
        observation_id="news-1",
        span_id="missing",
        as_of=_iso(T),
    )

    assert observation["error"]["code"] == "key_missing"
    assert "unknown observation" in observation["error"]["message"]
    assert span["error"]["code"] == "key_missing"
    assert "no source span" in span["error"]["message"]


@pytest.mark.parametrize("bad", ["2026-06-01T12:00:00", "yesterday"])
def test_a_bad_citation_cut_is_refused_by_name(bad: str) -> None:
    store = JanusStore(":memory:")
    _observation_with_span(store)
    payload = _call(
        _server(store), "janus_source_citation", observation_id="news-1", as_of=bad
    )

    assert "as_of" in payload["error"]["message"]


def _cli_provenance_takes_as_of() -> bool:
    """#524 adds ``as_of`` to ``ProvenanceTracer.require``; skip this until then."""

    import inspect

    from janus.memory.provenance import ProvenanceTracer

    return "as_of" in inspect.signature(ProvenanceTracer.require).parameters


@pytest.mark.skipif(
    not _cli_provenance_takes_as_of(),
    reason="#524 (CLI provenance --as-of) is not merged yet; runs once it is",
)
def test_the_citation_refusal_matches_the_cli_rule() -> None:
    """Same observation, same cut: both surfaces refuse or both allow (#524)."""

    from janus.memory.provenance import ProvenanceError, ProvenanceTracer

    store = JanusStore(":memory:")
    _observation_with_span(store, published_at=T)
    server = _server(store)
    tracer = ProvenanceTracer(store)

    for cut in (T, T - MINUTE):
        try:
            tracer.require("news-1", as_of=cut)
            cli = "allowed"
        except (ProvenanceError, ValueError):
            cli = "refused"
        payload = _call(
            server,
            "janus_source_citation",
            observation_id="news-1",
            as_of=_iso(cut),
        )
        mcp = "refused" if "error" in payload else "allowed"
        assert mcp == cli, cut


def test_docs_mark_source_citation_optional() -> None:
    docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")

    assert "| `janus_source_citation` | `optional` |" in docs


# --- #534: calibration at the MCP surface takes the cut ----------------------


def _settled_store() -> JanusStore:
    """One prediction settled before T, one settled after T but before T+1d."""

    store = JanusStore(":memory:")
    _thesis(store, "thesis-a", as_of=T - 2 * timedelta(days=1), created_at=T - 2 * timedelta(days=1))
    ledger = PredictionLedger(store)
    before = ledger.record(
        thesis_id="thesis-a",
        target="direction",
        horizon="1M",
        as_of=T - 2 * timedelta(days=1),
        model_version="logit-v1",
        features_hash="features-before",
        probability=0.9,
    )
    after = ledger.record(
        thesis_id="thesis-a",
        target="direction",
        horizon="1M",
        as_of=T - timedelta(days=1),
        model_version="logit-v1",
        features_hash="features-after",
        probability=0.2,
    )
    ledger.settle(
        before.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=T - HOUR,
        score=1.0,
    )
    ledger.settle(
        after.id,
        realized_value={"direction": "down"},
        source="test",
        realized_at=T + HOUR,
        score=0.0,
    )
    return store


def test_calibration_at_a_cut_does_not_count_a_later_settlement() -> None:
    server = _server(_settled_store())

    early = _call(server, "janus_calibrate", as_of=_iso(T))
    late = _call(server, "janus_calibrate", as_of=_iso(T + 2 * timedelta(days=1)))

    assert early["n"] == 1
    assert late["n"] == 2
    assert early["as_of"] == _iso(T)
    assert early["requested_as_of"] == _iso(T)


def test_a_default_calibration_read_is_unchanged() -> None:
    store = _settled_store()
    server = _server(store)

    payload = _call(server, "janus_calibrate")
    direct = _service(store).calibrate()

    assert payload == direct
    assert "requested_as_of" not in payload
    assert set(payload) == set(direct)


def test_the_calibration_resource_takes_the_cut_in_the_uri() -> None:
    _query_templates_only()
    server = _server(_settled_store())

    payload = _read(server, f"janus://calibration?as_of={_z(T)}")
    tool = _call(server, "janus_calibrate", as_of=_iso(T))

    assert payload["n"] == 1
    assert payload["as_of"] == _iso(T)
    assert payload["requested_as_of"] == _iso(T)
    assert payload == tool


def test_the_legacy_calibration_registration_does_not_answer_a_query() -> None:
    _no_query_templates_only()
    server = _server(_settled_store())

    with pytest.raises(Exception) as caught:
        asyncio.run(server.read_resource(f"janus://calibration?as_of={_z(T)}"))
    assert "unknown" in str(caught.value).lower()


def test_a_naive_cut_is_refused_by_calibrate_too() -> None:
    """#538 N1: one rule for every `optional` tool — a naive stamp is refused.

    ``janus_thesis_list`` already refused ``2026-06-01`` while ``janus_calibrate``
    read it as UTC and echoed it back, so the same argument meant two instants
    on two tools of the same surface.
    """

    store = _settled_store()

    payload = _call(_server(store), "janus_calibrate", as_of="2026-06-01")

    assert "as_of" in payload["error"]["message"]
    assert "timezone" in payload["error"]["message"]


def test_docs_mark_calibrate_optional_and_note_the_cli_halves() -> None:
    docs = (Path("docs") / "MCP.md").read_text(encoding="utf-8")

    assert "| `janus_calibrate` | `optional` |" in docs
    resources = docs[docs.index("## Resources") :]
    assert "`janus://calibration{?as_of}`" in resources
    assert "#520" in resources
