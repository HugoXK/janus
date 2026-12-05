"""#535: replaying one `as_of` must reproduce the alert document, cooldown included.

`docs/BRIEF_SCHEDULE.md` promises that a replay at the same instant inserts
nothing and leaves the document byte-identical. That only held for events
outside the cooldown, because the run's own `alert_state` rows were read back as
history. These cases put the event *inside* the cooldown on purpose: that is
where the promise was broken.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from janus.brief.alert_job import evaluate_alerts  # noqa: F401  (imported by the job)
from janus.brief.schedule import BriefSchedule, BriefScheduleError, run_scheduled_brief
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

NOW = datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc)


def _schedule(tmp_path: Path) -> BriefSchedule:
    return BriefSchedule(
        at="07:30",
        timezone="America/New_York",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
        job="thesis-alert",
    )


def _store(*, published_at: datetime) -> JanusStore:
    store = JanusStore(":memory:")
    store.insert_observation(
        Observation(
            id="filing-1",
            entity_id="ACME",
            kind=ObservationKind.filing,
            source="edgar",
            published_at=published_at,
            value={"form": "8-K"},
            raw_hash="hash",
        )
    )
    return store


def _document(run) -> dict:
    return json.loads(run.output.read_text(encoding="utf-8"))


def _lines(schedule: BriefSchedule) -> list[dict]:
    return [json.loads(line) for line in schedule.log_path.read_text().splitlines()]


def test_a_replay_inside_the_cooldown_is_byte_identical(tmp_path: Path) -> None:
    """AC1 + AC4: the second run must not overwrite `alerts: [filing]` with `[]`."""

    schedule = _schedule(tmp_path)
    store = _store(published_at=NOW - timedelta(hours=1))  # well inside the 1440 min cooldown

    first = run_scheduled_brief(store, schedule=schedule, now=NOW)
    first_bytes = first.output.read_text(encoding="utf-8")
    second = run_scheduled_brief(store, schedule=schedule, now=NOW)
    second_bytes = second.output.read_text(encoding="utf-8")

    # Both runs write the same timestamped name, so parse the capture, not the path.
    assert json.loads(first_bytes)["alerts"], "the fixture must fire on the first run"
    assert second_bytes == first_bytes
    assert _document(second)["counts"]["suppressed_by_cooldown"] == 0
    assert [line["recorded"] for line in _lines(schedule)] == [1, 0]

    rows = list(store.connection.execute("SELECT kind, entity_id, fired_at FROM alert_state"))
    assert len(rows) == 1


def test_a_genuinely_later_instant_is_still_suppressed(tmp_path: Path) -> None:
    """AC2: the cooldown is not the thing being removed."""

    schedule = _schedule(tmp_path)
    store = _store(published_at=NOW - timedelta(hours=1))

    run_scheduled_brief(store, schedule=schedule, now=NOW)
    later = run_scheduled_brief(store, schedule=schedule, now=NOW + timedelta(minutes=1))

    document = _document(later)
    assert document["alerts"] == []
    assert document["counts"]["suppressed_by_cooldown"] == 1


def test_returning_to_the_original_instant_reproduces_the_first_document(tmp_path: Path) -> None:
    """AC3: suppression looks at the row's own stamp, not at the latest run."""

    schedule = _schedule(tmp_path)
    store = _store(published_at=NOW - timedelta(hours=1))

    first = run_scheduled_brief(store, schedule=schedule, now=NOW)
    first_bytes = first.output.read_text(encoding="utf-8")
    run_scheduled_brief(store, schedule=schedule, now=NOW + timedelta(minutes=1))
    again = run_scheduled_brief(store, schedule=schedule, now=NOW)

    assert again.output.read_text(encoding="utf-8") == first_bytes


def test_a_naive_as_of_is_still_refused(tmp_path: Path) -> None:
    """AC5: this card must not loosen the timezone rule to make replay work."""

    schedule = _schedule(tmp_path)
    store = _store(published_at=NOW - timedelta(hours=1))

    with pytest.raises(BriefScheduleError) as excinfo:
        run_scheduled_brief(store, schedule=schedule, now=datetime(2026, 5, 4, 12, 0))

    assert "timezone-aware" in str(excinfo.value)
    assert "now" in str(excinfo.value)
