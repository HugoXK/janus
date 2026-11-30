from __future__ import annotations

import hashlib
import json
import random
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from janus.data.gdelt import GDELTSource
from janus.data.gdelt_enrich import (
    dedupe_syndicated,
    enrich,
    enrich_confidence,
    ingest_window,
    link_entities,
    normalize_headline,
)
from janus.memory.entities import Entity, EntityGraph
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

# Deliberately raw, exactly as ``EntityGraph.add_alias`` receives them: the
# index is normalized inside ``link_entities``, so a hand-built index and the
# graph's rows must both work.
ALIAS_INDEX = {"Acme Corp": "acme-001", "Acme": "acme-001"}


def _id(url: str) -> str:
    return f"gdelt:ACME:{hashlib.sha256(url.encode('utf-8')).hexdigest()[:24]}"


def _obs(
    url: str, title: str, domain: str, published_at: datetime
) -> Observation:
    return Observation(
        id=_id(url),
        entity_id="ACME",
        kind=ObservationKind.news,
        source="gdelt",
        published_at=published_at,
        observed_at=datetime(2026, 1, 6, tzinfo=timezone.utc),
        value={"title": title, "url": url, "domain": domain},
        confidence=0.5,
        raw_hash=hashlib.sha256(url.encode("utf-8")).hexdigest(),
        raw_uri=url,
    )


def _fixture() -> list[Observation]:
    """The card's fixture: seven articles, four headlines, five domains."""

    return [
        _obs(
            "https://alpha.example/a1",
            "ACME Corp wins LNG contract",
            "alpha.example",
            datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc),
        ),
        _obs(
            "https://beta.example/b7",
            "ACME Corp wins LNG contract - Beta Wire",
            "beta.example",
            datetime(2026, 1, 2, 13, 30, tzinfo=timezone.utc),
        ),
        _obs(
            "https://gamma.example/g3",
            "ACME Corp wins LNG contract",
            "gamma.example",
            datetime(2026, 1, 3, 2, 0, tzinfo=timezone.utc),
        ),
        _obs(
            "https://alpha.example/a9",
            "Regulator opens probe into shipping rates",
            "alpha.example",
            datetime(2026, 1, 3, 8, 0, tzinfo=timezone.utc),
        ),
        _obs(
            "https://delta.example/d1",
            "ACME: Q4 results beat estimates",
            "delta.example",
            datetime(2026, 1, 3, 9, 0, tzinfo=timezone.utc),
        ),
        _obs(
            "https://epsilon.example/e1",
            "Regulator opens probe into shipping rates",
            "epsilon.example",
            datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc),
        ),
        _obs(
            "https://gamma.example/g9",
            "Regulator opens probe into shipping rates",
            "gamma.example",
            datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc),
        ),
    ]


def test_normalize_headline_strips_only_suffixes_naming_a_batch_outlet() -> None:
    assert (
        normalize_headline("ACME Corp wins LNG contract - Beta Wire", {"beta"})
        == "acme corp wins lng contract"
    )
    assert (
        normalize_headline("ACME Corp wins LNG contract - Beta Wire")
        == "acme corp wins lng contract beta wire"
    )
    assert (
        normalize_headline("Acme shares fall - down 5%", {"beta"})
        == "acme shares fall down 5"
    )
    assert normalize_headline("ACME: Q4 -- results!") == "acme q4 results"


def test_dedupe_returns_four_rows_with_the_card_ids() -> None:
    deduped = dedupe_syndicated(_fixture())

    assert [item.id for item in deduped] == [
        "gdelt:ACME:ee38e8f98fa43b517926bb20",
        "gdelt:ACME:2b1aa89909bd883f75d968d7",
        "gdelt:ACME:e636af3e180d4fcf59dd1e70",
        "gdelt:ACME:170646932386a87fff6f1860",
    ]
    assert deduped[0].value["syndicated_from"] == [
        {"domain": "beta.example", "url": "https://beta.example/b7"},
        {"domain": "gamma.example", "url": "https://gamma.example/g3"},
    ]
    assert deduped[1].value["syndicated_from"] == [
        {"domain": "epsilon.example", "url": "https://epsilon.example/e1"}
    ]
    assert deduped[2].value["syndicated_from"] == []
    assert deduped[3].value["syndicated_from"] == []


def test_anchor_identity_is_unchanged_by_folding() -> None:
    source = _fixture()[0]
    anchor = dedupe_syndicated(_fixture())[0]

    assert (anchor.id, anchor.raw_uri, anchor.raw_hash) == (
        source.id,
        source.raw_uri,
        source.raw_hash,
    )
    assert anchor.value["url"] == source.value["url"]


def test_window_is_inclusive_from_the_anchor_and_49_hours_does_not_fold() -> None:
    deduped = dedupe_syndicated(_fixture())

    folded = {item.id: item for item in deduped}
    relevant = folded["gdelt:ACME:2b1aa89909bd883f75d968d7"]
    assert relevant.value["syndicated_from"] == [
        {"domain": "epsilon.example", "url": "https://epsilon.example/e1"}
    ]
    assert (
        "gdelt:ACME:170646932386a87fff6f1860" in folded
    ), "the 49-hour replica must survive as its own row"


def test_same_domain_pairs_are_never_folded() -> None:
    base = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    first = _obs(
        "https://alpha.example/x1", "Same outlet twice", "alpha.example", base
    )
    second = _obs(
        "https://alpha.example/x2",
        "Same outlet twice",
        "alpha.example",
        base + timedelta(hours=2),
    )

    deduped = dedupe_syndicated([second, first])

    assert len(deduped) == 2
    assert [item.value["syndicated_from"] for item in deduped] == [[], []]


def test_untitled_articles_are_kept_as_their_own_rows() -> None:
    base = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    deduped = dedupe_syndicated(
        [
            _obs("https://alpha.example/u1", "", "alpha.example", base),
            _obs(
                "https://beta.example/u2",
                "",
                "beta.example",
                base + timedelta(hours=1),
            ),
            _obs(
                "https://gamma.example/u3",
                "   ",
                "gamma.example",
                base + timedelta(hours=2),
            ),
        ]
    )

    assert len(deduped) == 3
    assert [item.value["syndicated_from"] for item in deduped] == [[], [], []]


def test_only_an_outlet_suffix_is_stripped_from_the_dedupe_key() -> None:
    base = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    deduped = dedupe_syndicated(
        [
            _obs(
                "https://alpha.example/s5",
                "Acme shares fall - down 5%",
                "alpha.example",
                base,
            ),
            _obs(
                "https://beta.example/s3",
                "Acme shares fall - down 3%",
                "beta.example",
                base + timedelta(hours=1),
            ),
        ]
    )

    assert len(deduped) == 2
    assert [item.value["syndicated_from"] for item in deduped] == [[], []]


def test_link_entities_sets_ids_and_method() -> None:
    linked = link_entities(dedupe_syndicated(_fixture()), ALIAS_INDEX)

    assert [item.value["entity_ids"] for item in linked] == [
        ["acme-001"],
        [],
        ["acme-001"],
        [],
    ]
    assert [item.value["link_method"] for item in linked] == [
        "alias_in_title",
        "unlinked",
        "alias_in_title",
        "unlinked",
    ]


def test_alias_matching_is_on_word_boundaries() -> None:
    observation = _obs(
        "https://alpha.example/z1",
        "Acmecorpauction opens",
        "alpha.example",
        datetime(2026, 1, 2, tzinfo=timezone.utc),
    )

    linked = link_entities([observation], ALIAS_INDEX)

    assert linked[0].value["entity_ids"] == []
    assert linked[0].value["link_method"] == "unlinked"


def test_two_entities_matched_yield_both_ids_sorted() -> None:
    observation = _obs(
        "https://alpha.example/z2",
        "ACME and Zenith settle",
        "alpha.example",
        datetime(2026, 1, 2, tzinfo=timezone.utc),
    )

    linked = link_entities([observation], {**ALIAS_INDEX, "zenith": "zenith-009"})

    assert linked[0].value["entity_ids"] == ["acme-001", "zenith-009"]


def test_enrich_confidence_matches_the_card_values() -> None:
    enriched = enrich(_fixture(), ALIAS_INDEX)

    assert [item.confidence for item in enriched] == [0.60, 0.40, 0.50, 0.40]


def test_confidence_is_clamped_and_rounded() -> None:
    value = {"link_method": "alias_in_title", "syndicated_from": [{}, {}]}
    observation = _obs(
        "https://alpha.example/z3", "t", "alpha.example", datetime(2026, 1, 2, tzinfo=timezone.utc)
    )
    pinned = observation.model_copy(update={"value": value})

    assert enrich_confidence(pinned) == 0.6


def test_ingest_window_is_utc_and_rejects_a_naive_as_of() -> None:
    as_of = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)

    assert ingest_window(as_of=as_of, lookback_hours=72) == (
        datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc),
        as_of,
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        ingest_window(datetime(2026, 1, 5, 12, 0))


def test_output_is_deterministic_under_shuffle() -> None:
    first = json.dumps(
        [item.model_dump(mode="json") for item in enrich(_fixture(), ALIAS_INDEX)],
        sort_keys=True,
    )
    shuffled = _fixture()
    random.Random(7).shuffle(shuffled)
    second = json.dumps(
        [item.model_dump(mode="json") for item in enrich(shuffled, ALIAS_INDEX)],
        sort_keys=True,
    )

    assert first == second


def test_store_round_trip_keeps_the_enriched_fields() -> None:
    store = JanusStore(":memory:")
    for observation in enrich(_fixture(), ALIAS_INDEX):
        store.insert_observation(observation)

    rows = store.query_observations_as_of(
        "ACME",
        as_of=datetime(2026, 1, 4, tzinfo=timezone.utc),
        kind=ObservationKind.news,
    )

    assert [row.id for row in rows] == [
        "gdelt:ACME:ee38e8f98fa43b517926bb20",
        "gdelt:ACME:2b1aa89909bd883f75d968d7",
        "gdelt:ACME:e636af3e180d4fcf59dd1e70",
    ]
    assert rows[0].value["entity_ids"] == ["acme-001"]
    assert rows[0].confidence == 0.6
    assert rows[1].value["syndicated_from"] == [
        {"domain": "epsilon.example", "url": "https://epsilon.example/e1"}
    ]


def _handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "articles": [
                {
                    "url": "https://alpha.example/a1",
                    "title": "ACME Corp wins LNG contract",
                    "seendate": "20260102T120000Z",
                    "domain": "alpha.example",
                    "language": "English",
                    "sourcecountry": "United States",
                },
                {
                    "url": "https://beta.example/b7",
                    "title": "ACME Corp wins LNG contract - Beta Wire",
                    "seendate": "20260102T133000Z",
                    "domain": "beta.example",
                    "language": "English",
                    "sourcecountry": "United States",
                },
            ]
        },
    )


def test_link_entities_normalizes_the_index_keys() -> None:
    observation = _obs(
        "https://alpha.example/n1",
        "ACME Corp wins",
        "alpha.example",
        datetime(2026, 1, 2, tzinfo=timezone.utc),
    )

    linked = link_entities([observation], {"Acme Corp": "acme-001"})

    assert linked[0].value["entity_ids"] == ["acme-001"]
    assert linked[0].value["link_method"] == "alias_in_title"


def test_all_aliases_returns_the_stored_normalized_key() -> None:
    graph = EntityGraph(JanusStore(":memory:"))
    graph.upsert(Entity(id="acme-001", name="ACME Corp"))
    graph.add_alias("Acme Corp.", "acme-001")

    assert [
        (item.alias, item.normalized, item.entity_id) for item in graph.all_aliases()
    ] == [("Acme Corp.", "acme corp", "acme-001")]


def test_entity_graph_index_links_through_the_adapter() -> None:
    graph = EntityGraph(JanusStore(":memory:"))
    graph.upsert(Entity(id="acme-001", name="ACME Corp"))
    graph.add_alias("Acme Corp", "acme-001")
    alias_index = {item.normalized: item.entity_id for item in graph.all_aliases()}

    source = GDELTSource(
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
        alias_index=alias_index,
    )
    observations = source.fetch(
        "ACME",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 6, tzinfo=timezone.utc),
    )

    assert [item.value["entity_ids"] for item in observations] == [["acme-001"]]
    assert observations[0].value["link_method"] == "alias_in_title"
    assert observations[0].confidence == 0.5


def test_fetch_returns_enriched_observations() -> None:
    source = GDELTSource(
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
        alias_index=ALIAS_INDEX,
    )
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 1, 6, tzinfo=timezone.utc)

    observations = source.fetch("ACME", start, end)

    assert len(observations) == 1
    stored = observations[0]
    assert stored.value["entity_ids"] == ["acme-001"]
    assert stored.value["link_method"] == "alias_in_title"
    assert stored.value["syndicated_from"] == [
        {"domain": "beta.example", "url": "https://beta.example/b7"}
    ]
    assert stored.confidence == 0.5


def test_entity_graph_all_aliases_is_ordered() -> None:
    graph = EntityGraph(JanusStore(":memory:"))
    graph.upsert(Entity(id="acme-001", name="ACME Corp"))
    graph.upsert(Entity(id="zenith-009", name="Zenith"))
    graph.add_alias("Acme Corp", "acme-001")
    graph.add_alias("Zenith", "zenith-009")

    aliases = graph.all_aliases()

    assert [(item.entity_id, item.alias) for item in aliases] == [
        ("acme-001", "Acme Corp"),
        ("zenith-009", "Zenith"),
    ]
