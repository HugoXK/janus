"""#131 — event study: abnormal returns and CAR around explicit windows."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone

import pytest

from janus.analysis.event_study import (
    EventStudyInsufficientError,
    EventStudyInputError,
    EventStudySpec,
    run_event_study,
)
from janus.analysis.event_templates import TemplateInsufficient
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

UTC = timezone.utc
START = date(2025, 9, 1)


def _sessions(count: int, start: date = START) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _price(store: JanusStore, obs_id: str, entity: str, day: date, close: float) -> None:
    published = datetime.combine(day, time(23, 59, 59), tzinfo=UTC)
    store.insert_observation(
        Observation(
            id=obs_id,
            entity_id=entity,
            kind=ObservationKind.price,
            source="test",
            published_at=published,
            observed_at=published,
            value={"date": day.isoformat(), "close": close},
            raw_hash=f"hash:{obs_id}",
        )
    )


def _seed_prices(
    store: JanusStore,
    *,
    entity: str = "AAA",
    count: int = 120,
    returns: dict[int, float] | None = None,
) -> list[date]:
    days = _sessions(count)
    close = 100.0
    for index, day in enumerate(days):
        if index and returns and index in returns:
            close *= 1.0 + returns[index]
        _price(store, f"px:{entity}:{day.isoformat()}", entity, day, close)
    return days


def _event(
    store: JanusStore,
    event_id: str,
    entity: str,
    day: date,
    *,
    event_type: str = "earnings",
    citations: list[str] | None = None,
) -> str:
    published = datetime.combine(day, time(23, 59, 59), tzinfo=UTC)
    value: dict[str, object] = {"event_type": event_type, "event_date": day.isoformat()}
    if citations is not None:
        value["citation_ids"] = citations
    store.insert_observation(
        Observation(
            id=event_id,
            entity_id=entity,
            kind=ObservationKind.news,
            source="test",
            published_at=published,
            observed_at=published,
            value=value,
            raw_hash=f"hash:{event_id}",
        )
    )
    return event_id


def _spec(**kwargs) -> EventStudySpec:
    options = {
        "event_types": ("earnings",),
        "estimation_window": (-30, -11),
        "event_window": (-1, 1),
        "min_events": 3,
    }
    options.update(kwargs)
    return EventStudySpec(**options)


def _three_event_store(as_of: datetime) -> tuple[JanusStore, list[date]]:
    store = JanusStore(":memory:")
    days = _seed_prices(store, entity="AAA", returns={30: 0.02})
    _seed_prices(store, entity="BBB", returns={60: -0.01})
    _seed_prices(store, entity="CCC", returns={90: 0.03})
    _event(store, "evt-1", "AAA", days[30])
    _event(store, "evt-2", "BBB", days[60])
    _event(store, "evt-3", "CCC", days[90])
    return store, days


def test_three_events_have_exact_ar_and_car() -> None:
    as_of = datetime(2026, 3, 2, tzinfo=UTC)
    store, _ = _three_event_store(as_of)
    report = run_event_study(store, spec=_spec(), as_of=as_of)

    assert report.n_events == 3
    first, second, third = report.events
    assert first.ar[0] == 0.0
    assert abs(first.ar[1] - 0.02) <= 1e-12
    assert first.ar[2] == 0.0
    assert abs(first.car - 0.02) <= 1e-12
    assert abs(second.car - (-0.01)) <= 1e-12
    assert abs(third.car - 0.03) <= 1e-12
    assert first.normal_return == 0.0
    assert abs(report.mean_car - sum(event.car for event in report.events) / 3) <= 1e-15
    assert report.median_car == pytest.approx(0.02, abs=1e-12)


def test_citations_resolve_at_the_clock() -> None:
    as_of = datetime(2026, 3, 2, tzinfo=UTC)
    store, _ = _three_event_store(as_of)
    report = run_event_study(store, spec=_spec(), as_of=as_of)

    for event in report.events:
        assert event.citations
        for citation in event.citations:
            found = store.get_observation(citation)
            assert found is not None
            assert found.published_at <= as_of


def test_same_input_is_byte_identical() -> None:
    as_of = datetime(2026, 3, 2, tzinfo=UTC)
    store, _ = _three_event_store(as_of)
    first = run_event_study(store, spec=_spec(), as_of=as_of)
    second = run_event_study(store, spec=_spec(), as_of=as_of)

    assert json.dumps(first.to_dict()) == json.dumps(second.to_dict())
    assert first.report_hash() == second.report_hash()


def test_events_before_as_of_are_invisible_and_not_counted() -> None:
    store = JanusStore(":memory:")
    days = _seed_prices(store, count=80)
    _event(store, "evt-early", "AAA", days[40])
    _event(store, "evt-late", "AAA", days[60])
    stamp = datetime.combine(days[50], time(23, 59, 59), tzinfo=UTC)

    report = run_event_study(store, spec=_spec(min_events=1), as_of=stamp)

    assert [event.event_id for event in report.events] == ["evt-early"]
    assert report.skipped_incomplete_window == ()
    assert report.skipped_no_citation == ()


def test_window_that_ends_after_as_of_is_excluded_and_counted() -> None:
    store = JanusStore(":memory:")
    days = _seed_prices(store, count=80)
    _event(store, "evt-scored", "AAA", days[40])
    _event(store, "evt-open", "AAA", days[60])
    early = datetime.combine(days[60], time(23, 59, 59), tzinfo=UTC)
    late = datetime.combine(days[61], time(23, 59, 59), tzinfo=UTC)

    before = run_event_study(store, spec=_spec(min_events=1), as_of=early)
    assert [event.event_id for event in before.events] == ["evt-scored"]
    assert before.skipped_incomplete_window == ("AAA:evt-open",)

    after = run_event_study(store, spec=_spec(min_events=2), as_of=late)
    assert [event.event_id for event in after.events] == ["evt-scored", "evt-open"]
    assert after.skipped_incomplete_window == ()


def test_event_without_resolvable_citation_is_skipped_and_counted() -> None:
    store = JanusStore(":memory:")
    days = _seed_prices(store, count=80)
    _event(store, "evt-ok", "AAA", days[40])
    _event(store, "evt-blind", "AAA", days[45], citations=["missing-observation"])
    stamp = datetime.combine(days[55], time(23, 59, 59), tzinfo=UTC)

    report = run_event_study(store, spec=_spec(min_events=1), as_of=stamp)

    assert [event.event_id for event in report.events] == ["evt-ok"]
    assert report.skipped_no_citation == ("AAA:evt-blind",)


def test_event_with_a_partly_resolvable_citation_is_skipped_and_counted() -> None:
    """Every named citation must resolve; a subset is not proof."""

    store = JanusStore(":memory:")
    days = _seed_prices(store, count=80)
    _event(store, "evt-ok", "AAA", days[40])
    _event(store, "evt-half", "AAA", days[45], citations=["evt-ok", "missing-observation"])
    stamp = datetime.combine(days[55], time(23, 59, 59), tzinfo=UTC)

    report = run_event_study(store, spec=_spec(min_events=1), as_of=stamp)

    assert [event.event_id for event in report.events] == ["evt-ok"]
    assert report.skipped_no_citation == ("AAA:evt-half",)


def test_event_date_without_a_session_is_counted_not_dropped() -> None:
    store = JanusStore(":memory:")
    days = _seed_prices(store, count=80)
    _event(store, "evt-ok", "AAA", days[40])
    weekend = days[41] + timedelta(days=1)
    while weekend.weekday() < 5:
        weekend += timedelta(days=1)
    _event(store, "evt-weekend", "AAA", weekend)
    stamp = datetime.combine(days[55], time(23, 59, 59), tzinfo=UTC)

    report = run_event_study(store, spec=_spec(min_events=1), as_of=stamp)

    assert [event.event_id for event in report.events] == ["evt-ok"]
    assert report.skipped_no_session == ("AAA:evt-weekend",)


def test_naive_as_of_is_rejected() -> None:
    store = JanusStore(":memory:")
    _seed_prices(store, count=40)
    with pytest.raises(ValueError, match="as_of must be timezone-aware"):
        run_event_study(store, spec=_spec(), as_of=datetime(2026, 3, 2))


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"event_types": ("merger",)}, "unknown event_type 'merger'"),
        ({"estimation_window": (-10, 0)}, "must end before the event"),
        ({"estimation_window": (-10, -20)}, "start <= end"),
        ({"estimation_window": (-5, -1), "event_window": (-3, 3)}, "must end before the event"),
        ({"event_window": (5, -5)}, "event window must be"),
        ({"event_window": (3, 3)}, "event window must be"),
        ({"min_events": 0}, "min_events"),
        ({"event_types": ()}, "at least one event type"),
    ],
)
def test_spec_validation_names_the_bad_input(kwargs: dict, needle: str) -> None:
    options = {
        "event_types": ("earnings",),
        "estimation_window": (-30, -11),
        "event_window": (-1, 1),
        "min_events": 3,
    }
    options.update(kwargs)
    with pytest.raises(EventStudyInputError, match=needle):
        EventStudySpec(**options)


def test_insufficient_estimation_history_names_the_entity() -> None:
    store = JanusStore(":memory:")
    days = _seed_prices(store, count=8, entity="THIN")
    _event(store, "evt-thin", "THIN", days[5])
    stamp = datetime.combine(days[7], time(23, 59, 59), tzinfo=UTC)

    with pytest.raises(EventStudyInsufficientError, match="THIN") as caught:
        run_event_study(store, spec=_spec(min_events=1), as_of=stamp)
    assert isinstance(caught.value, TemplateInsufficient)
    assert caught.value.min_n == 10


def test_too_few_events_carries_the_counts() -> None:
    store = JanusStore(":memory:")
    days = _seed_prices(store, count=80)
    _event(store, "evt-1", "AAA", days[40])
    stamp = datetime.combine(days[55], time(23, 59, 59), tzinfo=UTC)

    with pytest.raises(EventStudyInsufficientError) as caught:
        run_event_study(store, spec=_spec(min_events=3), as_of=stamp)
    assert caught.value.n == 1
    assert caught.value.min_n == 3
    assert "1" in str(caught.value) and "3" in str(caught.value)


def test_report_rows_sort_by_date_entity_event() -> None:
    store = JanusStore(":memory:")
    days = _seed_prices(store, entity="AAA", count=100)
    _seed_prices(store, entity="BBB", count=100)
    _event(store, "evt-b", "BBB", days[50])
    _event(store, "evt-a", "AAA", days[50])
    stamp = datetime.combine(days[70], time(23, 59, 59), tzinfo=UTC)

    report = run_event_study(store, spec=_spec(min_events=2), as_of=stamp)

    assert [(event.event_date, event.entity_id) for event in report.events] == [
        (days[50], "AAA"),
        (days[50], "BBB"),
    ]
    assert report.events[0].event_type == "earnings"
