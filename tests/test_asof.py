from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

from janus.memory.asof import assert_no_lookahead, observations_as_of
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore


def _obs(
    obs_id: str,
    published_at: datetime,
    *,
    value: float = 100.0,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    observed_at: datetime | None = None,
    snapshot_id: str | None = None,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id="ACME",
        kind=ObservationKind.price,
        source="test",
        published_at=published_at,
        observed_at=observed_at or published_at,
        valid_from=valid_from,
        valid_to=valid_to,
        value={"close": value},
        raw_hash=obs_id,
        snapshot_id=snapshot_id,
    )


def test_as_of_excludes_future_expired_and_not_yet_valid() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)

    store.insert_observation(_obs("past", as_of - timedelta(days=1)))
    store.insert_observation(_obs("future", as_of + timedelta(days=1)))
    store.insert_observation(
        _obs("not-yet-valid", as_of - timedelta(days=5), valid_from=as_of + timedelta(days=1))
    )
    store.insert_observation(
        _obs("expired", as_of - timedelta(days=10), valid_to=as_of - timedelta(days=2))
    )

    rows = store.query_observations_as_of("ACME", as_of)

    assert [row.id for row in rows] == ["past"]


def test_assert_no_lookahead_catches_future_rows() -> None:
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    rows = [_obs("future", as_of + timedelta(days=1))]

    with pytest.raises(ValueError, match="lookahead detected"):
        assert_no_lookahead(rows, as_of)


def test_wrapper_uses_as_of_query() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    store.insert_observation(_obs("past", as_of - timedelta(days=1)))
    store.insert_observation(_obs("future", as_of + timedelta(days=1)))

    rows = observations_as_of(store, "ACME", as_of)

    assert [row.id for row in rows] == ["past"]


def test_observed_mode_uses_ingest_time() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    store.insert_observation(
        _obs(
            "late-published",
            as_of + timedelta(days=1),
            observed_at=as_of - timedelta(days=1),
        )
    )

    assert store.query_observations_as_of("ACME", as_of) == []
    observed = store.query_observations_as_of("ACME", as_of, mode="observed")
    assert [row.id for row in observed] == ["late-published"]


def test_snapshot_filter() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    store.insert_observation(_obs("snap-1", as_of - timedelta(days=1), snapshot_id="s1"))
    store.insert_observation(_obs("snap-2", as_of - timedelta(days=1), snapshot_id="s2"))

    rows = store.query_observations_as_of("ACME", as_of, snapshot_id="s1")

    assert [row.id for row in rows] == ["snap-1"]


def test_pagination_is_stable() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    store.insert_observation(_obs("b", as_of))
    store.insert_observation(_obs("a", as_of))

    first = store.query_observations_as_of("ACME", as_of, limit=1, offset=0)
    second = store.query_observations_as_of("ACME", as_of, limit=1, offset=1)

    assert [row.id for row in first] == ["a"]
    assert [row.id for row in second] == ["b"]


def test_invalid_mode_and_pagination_are_rejected() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="mode"):
        store.query_observations_as_of("ACME", as_of, mode="future")
    with pytest.raises(ValueError, match="limit"):
        store.query_observations_as_of("ACME", as_of, limit=-1)
    with pytest.raises(ValueError, match="offset"):
        store.query_observations_as_of("ACME", as_of, offset=-1)


def test_randomized_as_of_invariant() -> None:
    rng = random.Random(7)
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    expected = set()

    for index in range(200):
        offset = rng.randint(-10, 10)
        published = as_of + timedelta(days=offset)
        store.insert_observation(_obs(str(index), published))
        if offset <= 0:
            expected.add(str(index))

    rows = store.query_observations_as_of("ACME", as_of)

    assert {row.id for row in rows} == expected
    assert all(row.published_at <= as_of for row in rows)


def test_store_can_page_the_newest_rows_first() -> None:
    store = JanusStore(":memory:")
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index in range(10):
        store.insert_observation(_obs(str(index), start + timedelta(days=index)))
    as_of = start + timedelta(days=20)

    newest = store.query_observations_as_of("ACME", as_of, limit=3, newest_first=True)

    assert [row.id for row in newest] == ["9", "8", "7"]
    assert [row.id for row in store.query_observations_as_of("ACME", as_of, limit=3)] == [
        "0",
        "1",
        "2",
    ]


# --- #464: the as-of cut is the instant, not the ISO text -------------------

_SAME_INSTANT_SPELLINGS = (
    "2026-01-01T17:00:00Z",
    "2026-01-01T17:00:00+00:00",
    "2026-01-02T01:00:00+08:00",
)


@pytest.mark.parametrize("spelling", _SAME_INSTANT_SPELLINGS)
def test_the_same_instant_in_any_offset_reads_the_same_rows(spelling: str) -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("before", datetime(2026, 1, 1, 16, 0, tzinfo=timezone.utc)))
    store.insert_observation(_obs("future", datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)))

    rows = store.query_observations_as_of("ACME", datetime.fromisoformat(spelling))

    assert [row.id for row in rows] == ["before"]


def test_the_three_spellings_of_one_instant_return_identical_rows() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("past", datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)))
    store.insert_observation(_obs("future", datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)))

    result = {
        spelling: [
            row.id
            for row in store.query_observations_as_of(
                "ACME", datetime.fromisoformat(spelling)
            )
        ]
        for spelling in _SAME_INSTANT_SPELLINGS
    }

    assert set(map(tuple, result.values())) == {("past",)}


@pytest.mark.parametrize("spelling", _SAME_INSTANT_SPELLINGS)
def test_the_observed_clock_uses_the_same_instant_across_offsets(spelling: str) -> None:
    store = JanusStore(":memory:")
    published = datetime(2026, 1, 1, 16, 0, tzinfo=timezone.utc)
    store.insert_observation(
        _obs("before", published, observed_at=datetime(2026, 1, 1, 16, 30, tzinfo=timezone.utc))
    )
    store.insert_observation(
        _obs("future", published, observed_at=datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc))
    )

    rows = store.query_observations_as_of(
        "ACME", datetime.fromisoformat(spelling), mode="observed"
    )

    assert [row.id for row in rows] == ["before"]


def test_the_validity_window_is_compared_on_the_instant_not_the_text() -> None:
    store = JanusStore(":memory:")
    published = datetime(2026, 1, 1, 16, 0, tzinfo=timezone.utc)
    store.insert_observation(
        _obs(
            "not-yet-valid",
            published,
            valid_from=datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc),
        )
    )
    store.insert_observation(
        _obs(
            "still-valid",
            published,
            valid_to=datetime(2026, 1, 1, 17, 30, tzinfo=timezone.utc),
        )
    )
    utc = datetime(2026, 1, 1, 17, 0, tzinfo=timezone.utc)
    cst = datetime(2026, 1, 2, 1, 0, tzinfo=timezone(timedelta(hours=8)))

    assert [row.id for row in store.query_observations_as_of("ACME", utc)] == ["still-valid"]
    assert [row.id for row in store.query_observations_as_of("ACME", cst)] == ["still-valid"]


def test_search_observations_compares_the_instant_not_the_text() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("past", datetime(2026, 1, 1, 16, 0, tzinfo=timezone.utc)))
    store.insert_observation(_obs("future", datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)))
    cst = datetime(2026, 1, 2, 1, 0, tzinfo=timezone(timedelta(hours=8)))

    rows = store.search_observations("ACME", "close", cst)

    assert [row.id for row in rows] == ["past"]


def _window_boundary_rows(as_of: datetime) -> list[Observation]:
    """Five rows on the validity edges: A and D inside, B and C outside, E open."""

    published = as_of - timedelta(days=1)
    return [
        _obs("A", published, valid_from=as_of),
        _obs("B", published, valid_to=as_of),
        _obs("C", published, valid_from=as_of + timedelta(seconds=1)),
        _obs("D", published, valid_to=as_of + timedelta(seconds=1)),
        _obs("E", published),
    ]


def test_search_observations_respects_the_validity_window() -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    for row in _window_boundary_rows(as_of):
        store.insert_observation(row)

    rows = store.search_observations("ACME", "close", as_of)

    # valid_from == as_of is in (<=), valid_to == as_of is out (>); the not-yet
    # valid row is out and the still-valid row is in. Order is published_at DESC,
    # id ASC and every row shares the same published_at.
    assert [row.id for row in rows] == ["A", "D", "E"]


@pytest.mark.parametrize("mode", ["published", "observed"])
def test_count_and_list_share_the_validity_window(mode: str) -> None:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    for row in _window_boundary_rows(as_of):
        store.insert_observation(row)

    # Absolute count, not count == len(page): dropping valid_to from the shared
    # predicate moves both sides to 4 and only the literal 3 catches it, while
    # flipping <= to < moves both to 2.
    assert store.count_observations_as_of("ACME", as_of, mode=mode) == 3
    assert [
        row.id for row in store.query_observations_as_of("ACME", as_of, mode=mode, limit=None)
    ] == ["A", "D", "E"]
