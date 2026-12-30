from __future__ import annotations

import re
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from janus.analysis.events import (
    DEFAULT_EVENT_WINDOWS_DAYS,
    EventTimeError,
    MissingProvenance,
    UnknownEventType,
    compute_event_features,
    events_from_observations,
    extract_events,
    load_event_windows,
    normalize_event,
)
from janus.analysis.features import compute_features
from janus.config import Settings
from janus.memory.models import Observation, ObservationKind

AS_OF = datetime(2026, 3, 1, tzinfo=timezone.utc)
ENTITY = "ACME"

EVENTS = [
    {
        "event_type": "earnings",
        "entity_id": ENTITY,
        "published_at": "2026-02-20T13:30:00Z",
        "source_observation_id": "obs-earnings",
        "payload": {"eps": 2.1, "fiscal_quarter": "2026Q4"},
    },
    {
        "event_type": "guidance",
        "entity_id": ENTITY,
        "published_at": "2026-02-10T21:00:00Z",
        "source_observation_id": "obs-guidance",
        "payload": {"direction": "raise"},
    },
    {
        "event_type": "m&a",
        "entity_id": ENTITY,
        "published_at": "2026-01-15T12:00:00Z",
        "source_observation_id": "obs-ma",
        "payload": {"target": "INITECH"},
    },
    # Published after `as_of`: extracted, but never visible to the report.
    {
        "event_type": "ma",
        "entity_id": ENTITY,
        "published_at": "2026-03-05T12:00:00Z",
        "source_observation_id": "obs-future",
        "payload": {"target": "LATER"},
    },
    # No source observation: skipped and counted, never silently dropped.
    {
        "event_type": "guidance",
        "entity_id": ENTITY,
        "published_at": "2026-02-01T12:00:00Z",
        "payload": {"direction": "cut"},
    },
]


def _prices() -> pd.DataFrame:
    index = pd.date_range("2025-01-01", periods=120, freq="D")
    close = pd.Series(np.linspace(100, 120, 120), index=index)
    return pd.DataFrame({"close": close}, index=index)


def test_fixture_extracts_one_normalized_record_per_event() -> None:
    extraction = extract_events(EVENTS)

    assert len(extraction.events) == 4
    assert extraction.skipped_no_provenance == ("guidance:ACME:2026-02-01T12:00:00+00:00",)
    by_type = {event.event_type: event for event in extraction.events}
    assert set(by_type) == {"earnings", "guidance", "ma"}
    assert by_type["earnings"].entity_id == ENTITY
    assert by_type["earnings"].payload == {"eps": 2.1, "fiscal_quarter": "2026Q4"}
    ma_event = next(
        event for event in extraction.events if event.source_observation_id == "obs-ma"
    )
    assert ma_event.event_type == "ma"
    assert ma_event.published_at == datetime(2026, 1, 15, 12, tzinfo=timezone.utc)

    ids = [event.event_id for event in extraction.events]
    assert len(set(ids)) == 4
    assert all(re.fullmatch(r"evt_[0-9a-f]{32}", event_id) for event_id in ids)


def test_event_id_is_stable_and_ignores_payload_key_order() -> None:
    first = normalize_event(
        {
            "event_type": "earnings",
            "entity_id": ENTITY,
            "published_at": "2026-02-20T13:30:00Z",
            "source_observation_id": "obs-earnings",
            "payload": {"a": 1, "b": 2},
        }
    )
    second = normalize_event(
        {
            "event_type": "earnings",
            "entity_id": ENTITY,
            "published_at": "2026-02-20T13:30:00Z",
            "source_observation_id": "obs-earnings",
            "payload": {"b": 2, "a": 1},
        }
    )

    assert first.event_id == second.event_id
    assert first == second
    assert normalize_event(EVENTS[0]).event_id == normalize_event(EVENTS[0]).event_id


def test_event_after_as_of_has_no_flag() -> None:
    future = [EVENTS[3]]
    report = compute_event_features(
        future, as_of=AS_OF, windows=DEFAULT_EVENT_WINDOWS_DAYS, entity_id=ENTITY
    )

    assert report.features == {}
    assert report.provenance == {}
    assert report.skipped_no_provenance == []


def test_future_event_cannot_change_an_earlier_flag_vector() -> None:
    visible_only = [EVENTS[0], EVENTS[1], EVENTS[2]]
    with_future = visible_only + [EVENTS[3]]
    windows = dict(DEFAULT_EVENT_WINDOWS_DAYS)

    baseline = compute_event_features(
        visible_only, as_of=AS_OF, windows=windows, entity_id=ENTITY
    )
    shifted = compute_event_features(
        with_future, as_of=AS_OF, windows=windows, entity_id=ENTITY
    )

    assert baseline.features == shifted.features
    assert baseline.provenance == shifted.provenance
    assert baseline.to_dict() == shifted.to_dict()


def test_naive_or_missing_published_at_raises_naming_the_field() -> None:
    base = dict(EVENTS[0])
    naive_datetime = dict(base, published_at=datetime(2026, 2, 20, 13, 30))
    naive_string = dict(base, published_at="2026-02-20T13:30:00")
    missing = dict(base)
    missing.pop("published_at")

    for row in (naive_datetime, naive_string, missing):
        with pytest.raises(EventTimeError, match="published_at"):
            normalize_event(row)


def test_unknown_event_type_raises_a_typed_error_naming_it() -> None:
    row = dict(EVENTS[0], event_type="dividend")

    with pytest.raises(UnknownEventType) as caught:
        normalize_event(row)
    assert "dividend" in str(caught.value)


def test_litigation_and_insider_events_emit_flags_and_provenance() -> None:
    rows = [
        {
            "event_type": "litigation",
            "entity_id": ENTITY,
            "published_at": "2026-02-15T12:00:00Z",
            "source_observation_id": "obs-litigation",
            "payload": {"case": "patent"},
        },
        {
            "event_type": "insider",
            "entity_id": ENTITY,
            "published_at": "2026-02-18T12:00:00Z",
            "source_observation_id": "obs-insider",
            "payload": {"role": "CFO"},
        },
    ]
    report = compute_event_features(
        rows, as_of=AS_OF, windows=DEFAULT_EVENT_WINDOWS_DAYS, entity_id=ENTITY
    )

    assert report.features == {
        "event_litigation_30d": True,
        "event_insider_30d": True,
    }
    assert report.provenance["event_litigation_30d"] == ["obs-litigation"]
    assert report.provenance["event_insider_30d"] == ["obs-insider"]
    assert normalize_event(rows[0]).event_type == "litigation"
    assert normalize_event(rows[1]).event_type == "insider"


def test_new_event_windows_follow_configuration_overrides() -> None:
    settings = Settings(
        data={"analysis": {"event_windows": {"litigation": 5, "insider": 7}}}
    )
    windows = load_event_windows(settings)
    assert windows == {
        "earnings": 30,
        "guidance": 30,
        "ma": 30,
        "litigation": 5,
        "insider": 7,
    }

    rows = [
        {
            "event_type": "litigation",
            "entity_id": ENTITY,
            "published_at": "2026-02-26T12:00:00Z",
            "source_observation_id": "obs-litigation",
        },
        {
            "event_type": "insider",
            "entity_id": ENTITY,
            "published_at": "2026-02-25T12:00:00Z",
            "source_observation_id": "obs-insider",
        },
    ]
    report = compute_event_features(rows, as_of=AS_OF, windows=windows, entity_id=ENTITY)
    assert report.features == {"event_litigation_5d": True, "event_insider_7d": True}
    assert report.provenance["event_litigation_5d"] == ["obs-litigation"]
    assert report.provenance["event_insider_7d"] == ["obs-insider"]

    stale = compute_event_features(
        [dict(rows[0], published_at="2026-02-20T12:00:00Z")],
        as_of=AS_OF,
        windows=windows,
        entity_id=ENTITY,
    )
    assert stale.features == {}


def test_new_event_types_keep_point_in_time_and_provenance_rules() -> None:
    base = {
        "event_type": "litigation",
        "entity_id": ENTITY,
        "published_at": "2026-02-15T12:00:00Z",
    }
    naive = dict(base, published_at="2026-02-15T12:00:00")
    with pytest.raises(EventTimeError, match="published_at"):
        normalize_event(naive)
    with pytest.raises(MissingProvenance, match="source_observation_id"):
        normalize_event(base)

    rows = [
        dict(base, source_observation_id="obs-litigation"),
        dict(
            base,
            event_type="insider",
            published_at="2026-02-18T12:00:00Z",
            source_observation_id="obs-insider",
        ),
    ]
    first = compute_event_features(
        rows, as_of=AS_OF, windows=DEFAULT_EVENT_WINDOWS_DAYS, entity_id=ENTITY
    )
    second = compute_event_features(
        list(reversed(rows)),
        as_of=AS_OF,
        windows=DEFAULT_EVENT_WINDOWS_DAYS,
        entity_id=ENTITY,
    )
    assert first.to_dict() == second.to_dict()
    future = dict(
        base, published_at="2026-03-05T12:00:00Z", source_observation_id="obs-future"
    )
    withheld = compute_event_features(
        rows + [future],
        as_of=AS_OF,
        windows=DEFAULT_EVENT_WINDOWS_DAYS,
        entity_id=ENTITY,
    )
    assert withheld.provenance["event_litigation_30d"] == ["obs-litigation"]
    assert withheld.to_dict() == first.to_dict()


def test_event_without_provenance_is_skipped_and_counted() -> None:
    extraction = extract_events([EVENTS[0], EVENTS[4]])

    assert [event.source_observation_id for event in extraction.events] == ["obs-earnings"]
    assert extraction.skipped_count == 1
    with pytest.raises(MissingProvenance, match="source_observation_id"):
        normalize_event(EVENTS[4])


def test_flags_expose_configured_windows_and_trace_to_provenance() -> None:
    report = compute_event_features(
        EVENTS,
        as_of=AS_OF,
        windows=DEFAULT_EVENT_WINDOWS_DAYS,
        entity_id=ENTITY,
    )

    assert report.features == {"event_earnings_30d": True, "event_guidance_30d": True}
    assert report.provenance["event_earnings_30d"] == ["obs-earnings"]
    assert report.provenance["event_guidance_30d"] == ["obs-guidance"]
    # The 2026-01-15 M&A event is outside the 30-day window, so it has no flag.
    assert "event_ma_30d" not in report.features
    assert report.skipped_no_provenance == ["guidance:ACME:2026-02-01T12:00:00+00:00"]


def test_window_lengths_come_from_configuration() -> None:
    settings = Settings(data={"analysis": {"event_windows": {"earnings": 5}}})
    windows = load_event_windows(settings)

    assert windows["earnings"] == 5
    assert windows["guidance"] == DEFAULT_EVENT_WINDOWS_DAYS["guidance"]

    recent = dict(EVENTS[0], published_at="2026-02-26T12:00:00Z")
    report = compute_event_features(
        [recent], as_of=AS_OF, windows=windows, entity_id=ENTITY
    )
    assert report.features == {"event_earnings_5d": True}

    stale = compute_event_features(
        [EVENTS[0]], as_of=AS_OF, windows=windows, entity_id=ENTITY
    )
    assert stale.features == {}


def test_flag_vector_is_deterministic_for_same_rows_and_as_of() -> None:
    windows = dict(DEFAULT_EVENT_WINDOWS_DAYS)
    first = compute_event_features(EVENTS, as_of=AS_OF, windows=windows, entity_id=ENTITY)
    second = compute_event_features(
        list(reversed(EVENTS)), as_of=AS_OF, windows=windows, entity_id=ENTITY
    )

    assert first.features == second.features
    assert first.provenance == second.provenance
    assert first.skipped_no_provenance == second.skipped_no_provenance


def test_entity_filter_keeps_other_entities_out_of_the_vector() -> None:
    other = dict(EVENTS[0], entity_id="OTHER", source_observation_id="obs-other")
    report = compute_event_features(
        EVENTS + [other],
        as_of=AS_OF,
        windows=DEFAULT_EVENT_WINDOWS_DAYS,
        entity_id=ENTITY,
    )

    assert report.provenance["event_earnings_30d"] == ["obs-earnings"]


def test_event_flags_join_the_price_feature_vector() -> None:
    windows = dict(DEFAULT_EVENT_WINDOWS_DAYS)
    with_events = compute_features(
        _prices(),
        as_of=AS_OF,
        events=EVENTS,
        event_windows=windows,
        entity_id=ENTITY,
    )
    without_events = compute_features(_prices(), as_of=AS_OF)

    assert with_events["event_earnings_30d"] is True
    assert with_events["event_guidance_30d"] is True
    assert "event_ma_30d" not in with_events
    assert not [name for name in without_events if name.startswith("event_")]


def test_tagged_observations_become_event_rows_with_provenance() -> None:
    observation = Observation(
        id="obs-news",
        entity_id=ENTITY,
        kind=ObservationKind.news,
        source="newswire",
        published_at=datetime(2026, 2, 20, 13, 30, tzinfo=timezone.utc),
        value={"event_type": "earnings", "headline": "ACME reports Q4"},
        raw_hash="hash:obs-news",
    )
    rows = events_from_observations([observation])
    report = compute_event_features(
        rows, as_of=AS_OF, windows=DEFAULT_EVENT_WINDOWS_DAYS, entity_id=ENTITY
    )

    assert report.features == {"event_earnings_30d": True}
    assert report.provenance["event_earnings_30d"] == ["obs-news"]
