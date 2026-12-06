"""#536: a failed write must not advance `alert_state`.

The bug this file pins is an ordering bug, so the tests are about ordering:
the run's store effect must happen only after a document exists on disk. Both
of the first two cases are red against the pre-fix code — that is deliberate,
because a test that passes before and after proves nothing about the fix.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from janus.brief import schedule as schedule_module
from janus.brief.schedule import BriefRunError, BriefSchedule, run_scheduled_brief
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

NOW = datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc)


def _schedule(tmp_path: Path, *, retries: int) -> BriefSchedule:
    return BriefSchedule(
        at="07:30",
        timezone="America/New_York",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
        job="thesis-alert",
        retries=retries,
        backoff_seconds=0.0,
    )


def _store(*, published_at: datetime | None = None) -> JanusStore:
    store = JanusStore(":memory:")
    store.insert_observation(
        Observation(
            id="filing-1",
            entity_id="ACME",
            kind=ObservationKind.filing,
            source="edgar",
            published_at=published_at or NOW - timedelta(days=3),
            value={"form": "8-K"},
            raw_hash="hash",
        )
    )
    return store


def _alert_rows(store: JanusStore) -> list[tuple]:
    return list(store.connection.execute("SELECT kind, entity_id, fired_at FROM alert_state"))


def _lines(schedule: BriefSchedule) -> list[dict]:
    return [json.loads(line) for line in schedule.log_path.read_text().splitlines()]


def _fail_first_write(monkeypatch: pytest.MonkeyPatch, calls: dict) -> None:
    """The first `_write_output` raises, every later one succeeds."""

    real = schedule_module._write_output

    def flaky(output: Path, payload: dict) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        real(output, payload)

    monkeypatch.setattr(schedule_module, "_write_output", flaky)


def test_a_retry_after_a_failed_write_still_emits_the_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1 + AC2: the retried document carries the batch, and one row is recorded."""

    schedule = _schedule(tmp_path, retries=1)
    # Ten minutes old, so the event is *inside* the one-day cooldown: that is
    # the case where attempt 1's own `record_alerts` makes attempt 2 rebuild an
    # empty batch and the run reports `status: ok` with `alerts: []`.
    store = _store(published_at=NOW - timedelta(minutes=10))
    _fail_first_write(monkeypatch, {"n": 0})

    run = run_scheduled_brief(store, schedule=schedule, now=NOW, sleep=lambda _s: None)

    document = json.loads(run.output.read_text(encoding="utf-8"))
    assert [alert["kind"] for alert in document["alerts"]] == ["filing"]
    assert document["counts"]["alerts"] == 1
    assert len(_alert_rows(store)) == 1

    lines = _lines(schedule)
    assert [line["status"] for line in lines] == ["failed", "ok"]
    assert lines[1]["alerts"] == 1
    assert lines[1]["recorded"] in (0, 1)


def test_exhausting_every_attempt_leaves_alert_state_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3 + AC4 + AC5: no document, no recorded alert, and no lasting suppression."""

    schedule = _schedule(tmp_path, retries=1)
    store = _store()
    before = _alert_rows(store)

    def boom(output: Path, payload: dict) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(schedule_module, "_write_output", boom)

    with pytest.raises(BriefRunError, match=r"after 2 attempt\(s\)"):
        run_scheduled_brief(store, schedule=schedule, now=NOW, sleep=lambda _s: None)

    assert _alert_rows(store) == before
    assert [line["status"] for line in _lines(schedule)] == ["failed", "failed"]
    outputs = sorted(path.name for path in schedule.output_dir.iterdir())
    assert outputs == ["run.log"]

    # A later, healthy run still fires: the failed attempts suppressed nothing.
    monkeypatch.undo()
    later = run_scheduled_brief(
        store, schedule=schedule, now=NOW + timedelta(minutes=1), sleep=lambda _s: None
    )
    document = json.loads(later.output.read_text(encoding="utf-8"))
    assert [alert["kind"] for alert in document["alerts"]] == ["filing"]
    assert document["counts"]["alerts"] == 1


def _fail_commits(
    monkeypatch: pytest.MonkeyPatch, failures: int, calls: dict[str, int]
) -> None:
    """`record_alerts` raises a real driver exception for the first N commits.

    The card requires the driver's own exception class, not a `RuntimeError`
    stub: the bug is that a raw `sqlite3.OperationalError` escapes, and a stub
    would never look like one.
    """

    import sqlite3

    from janus.brief import alert_job

    real = alert_job.record_alerts

    def flaky(store, batch, **kwargs):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] <= failures:
            raise sqlite3.OperationalError("database is locked")
        return real(store, batch, **kwargs)

    monkeypatch.setattr(alert_job, "record_alerts", flaky)


def test_a_store_failure_after_a_successful_write_is_a_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#546 AC1 + AC2: the commit failure gets a log line and a `BriefRunError`."""

    schedule = _schedule(tmp_path, retries=0)
    store = _store()
    _fail_commits(monkeypatch, failures=1, calls={"n": 0})

    with pytest.raises(BriefRunError, match=r"^thesis-alert run failed: .*locked"):
        run_scheduled_brief(store, schedule=schedule, now=NOW, sleep=lambda _s: None)

    assert _alert_rows(store) == []
    lines = _lines(schedule)
    assert [line["status"] for line in lines] == ["failed"]
    # `attempt` is stamped only when more than one attempt can happen, which is
    # the #417/#419 shape this card keeps; with `retries=0` one line has no key.
    assert "attempt" not in lines[0]
    assert "locked" in lines[0]["error"]
    # The document was written before the store failed, so it stays: the
    # evidence of the run is what the retry re-renders over.
    assert sorted(path.name for path in schedule.output_dir.iterdir()) == [
        "alerts-20260504T120000Z.json",
        "run.log",
    ]


def test_a_store_failure_is_retried_and_the_second_attempt_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#546 AC3: a flaky commit is retried, and the last attempt is the real one."""

    schedule = _schedule(tmp_path, retries=1)
    store = _store()
    calls = {"n": 0}
    _fail_commits(monkeypatch, failures=1, calls=calls)

    run = run_scheduled_brief(store, schedule=schedule, now=NOW, sleep=lambda _s: None)

    assert calls["n"] == 2
    assert len(_alert_rows(store)) == 1
    lines = _lines(schedule)
    assert [line["status"] for line in lines] == ["failed", "ok"]
    assert lines[0]["attempt"] == 1
    assert lines[1]["attempt"] == 2
    assert lines[1]["output"] == str(run.output)
    document = json.loads(run.output.read_text(encoding="utf-8"))
    assert document["counts"]["alerts"] == 1
