from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.health import (
    CEILING_SECONDS,
    FLOOR_SECONDS,
    SourceHealthError,
    SourceRun,
    health_score,
    next_poll_interval,
)
from janus.data.rss import RSSSource
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()
AS_OF = "2026-02-10T00:00:00Z"
CLOCK = datetime(2026, 2, 10, tzinfo=timezone.utc)


def _run_row(
    store: JanusStore,
    identifier: str,
    source: str,
    started_at: str,
    finished_at: str | None,
    status: str,
    fetched: int = 0,
    failed: int = 0,
    counts: str | None = None,
) -> None:
    payload = (
        counts
        if counts is not None
        else json.dumps(
            {
                "fetched": fetched,
                "failed": failed,
                "stored": fetched - failed,
                "dead_letters": failed,
            }
        )
    )
    store.connection.execute(
        """
        INSERT INTO ingestion_run
        (id, source, started_at, finished_at, status, counts)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (identifier, source, started_at, finished_at, status, payload),
    )
    store.connection.commit()


def _observation(store: JanusStore, source: str, published_at: datetime) -> None:
    store.insert_observation(
        Observation(
            id=f"obs-{source}",
            entity_id="ACME",
            kind=ObservationKind.news,
            source=source,
            published_at=published_at,
            value={"title": "story"},
            raw_hash="hash",
        )
    )


def _seed(path: Path) -> Path:
    store = JanusStore(path)
    _run_row(
        store,
        "run-good",
        "good",
        "2026-02-09T22:00:00+00:00",
        "2026-02-09T23:00:00+00:00",
        "completed",
        fetched=10,
    )
    _run_row(
        store,
        "run-bad-1",
        "bad",
        "2026-02-06T22:00:00+00:00",
        "2026-02-07T00:00:00+00:00",
        "completed",
        fetched=10,
    )
    _run_row(
        store,
        "run-bad-2",
        "bad",
        "2026-02-08T22:00:00+00:00",
        "2026-02-08T23:00:00+00:00",
        "partial",
        fetched=10,
        failed=5,
    )
    _run_row(
        store,
        "run-broken",
        "broken",
        "2026-02-09T20:00:00+00:00",
        "2026-02-09T21:00:00+00:00",
        "completed",
        counts="{}",
    )
    _observation(store, "never", datetime(2026, 1, 1, tzinfo=timezone.utc))
    return path


def _invoke(path: Path, *args: str):
    return runner.invoke(app, ["sources", "health", "--db", str(path), *args])


def test_scores_are_ordered_and_componentized(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(path, "--as-of", AS_OF)

    assert result.exit_code == 0, result.output
    lines = {
        line.split()[0]: line
        for line in result.output.splitlines()
        if line and not line.startswith("error:")
    }
    assert lines["bad"].count("score=") == 1
    assert lines["good"].count("recency=") == 1
    good_score = float(lines["good"].split("score=")[1])
    bad_score = float(lines["bad"].split("score=")[1])
    assert good_score > bad_score
    assert lines["good"].split()[1] == "status=healthy"
    assert lines["bad"].split()[1] == "status=failing"
    assert result.output.index("bad ") < result.output.index("good ")


def test_source_with_no_runs_is_insufficient(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(path, "--as-of", AS_OF, "--json")

    assert result.exit_code == 0, result.output
    payload = {row["source"]: row for row in json.loads(result.output)}
    assert payload["never"]["status"] == "insufficient data"
    assert payload["never"]["score"] is None
    assert payload["never"]["error_rate"] is None
    assert payload["broken"]["status"] == "insufficient data"
    assert payload["broken"]["score"] is None


def test_text_row_for_insufficient_source_is_not_a_number(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(path, "--as-of", AS_OF)

    line = next(line for line in result.output.splitlines() if line.startswith("never "))
    assert "status=insufficient data" in line
    assert "score=n/a" in line
    assert "score=0" not in line
    assert "score=100" not in line


def test_next_poll_interval_is_monotone_and_bounded() -> None:
    intervals = [next_poll_interval(50.0, failures) for failures in range(11)]
    assert intervals == sorted(intervals)
    assert all(FLOOR_SECONDS <= value <= CEILING_SECONDS for value in intervals)
    assert next_poll_interval(100.0, 0) == FLOOR_SECONDS
    assert next_poll_interval(0.0, 10) == CEILING_SECONDS
    assert next_poll_interval(50.0, 3) == next_poll_interval(50.0, 3)


def test_next_poll_interval_rejects_bad_input() -> None:
    with pytest.raises(SourceHealthError, match="between 0 and 100"):
        next_poll_interval(101.0, 0)
    with pytest.raises(SourceHealthError, match="consecutive_failures"):
        next_poll_interval(50.0, -1)


def test_negative_age_is_an_error() -> None:
    run = SourceRun(
        source="late",
        started_at=datetime(2026, 2, 9, tzinfo=timezone.utc),
        finished_at=datetime(2026, 2, 11, tzinfo=timezone.utc),
        status="completed",
        fetched=10,
        failed=0,
    )
    with pytest.raises(SourceHealthError, match="negative age"):
        health_score([run], as_of=CLOCK)


def _inflight_store(path: Path, *, failed: int) -> Path:
    store = JanusStore(path)
    _run_row(
        store,
        "run-busy",
        "busy",
        "2026-02-08T21:00:00+00:00",
        "2026-02-08T22:00:00+00:00",
        "completed",
        fetched=100,
    )
    _run_row(
        store,
        "run-busy-inflight",
        "busy",
        "2026-02-09T23:00:00+00:00",
        "2026-02-10T01:00:00+00:00",
        "completed",
        fetched=100,
        failed=failed,
    )
    return path


INFLIGHT_AS_OF = "2026-02-10T00:30:00Z"


def test_inflight_run_at_the_clock_does_not_break_the_report(tmp_path: Path) -> None:
    path = _inflight_store(tmp_path / "janus.db", failed=0)
    result = _invoke(path, "--as-of", INFLIGHT_AS_OF, "--json")

    assert result.exit_code == 0, result.output
    payload = {row["source"]: row for row in json.loads(result.output)}
    busy = payload["busy"]
    assert busy["score"] is not None
    assert busy["status"] == "healthy"


def test_inflight_failures_do_not_enter_the_score(tmp_path: Path) -> None:
    path = _inflight_store(tmp_path / "janus.db", failed=100)
    result = _invoke(path, "--as-of", INFLIGHT_AS_OF, "--json")

    assert result.exit_code == 0, result.output
    busy = json.loads(result.output)[0]
    assert busy["source"] == "busy"
    assert busy["failure_count"] == 0
    assert busy["error_rate"] == 0.0
    assert busy["availability"] == 1.0
    assert busy["score"] == pytest.approx(81.59722222222223)


def test_determinism_across_insertion_order(tmp_path: Path) -> None:
    first = _seed(tmp_path / "one.db")
    second = JanusStore(tmp_path / "two.db")
    _run_row(
        second,
        "run-bad-2",
        "bad",
        "2026-02-08T22:00:00+00:00",
        "2026-02-08T23:00:00+00:00",
        "partial",
        fetched=10,
        failed=5,
    )
    _run_row(
        second,
        "run-good",
        "good",
        "2026-02-09T22:00:00+00:00",
        "2026-02-09T23:00:00+00:00",
        "completed",
        fetched=10,
    )
    _run_row(
        second,
        "run-bad-1",
        "bad",
        "2026-02-06T22:00:00+00:00",
        "2026-02-07T00:00:00+00:00",
        "completed",
        fetched=10,
    )
    _run_row(
        second,
        "run-broken",
        "broken",
        "2026-02-09T20:00:00+00:00",
        "2026-02-09T21:00:00+00:00",
        "completed",
        counts="{}",
    )
    _observation(second, "never", datetime(2026, 1, 1, tzinfo=timezone.utc))

    assert _invoke(first, "--as-of", AS_OF).output == _invoke(second.path, "--as-of", AS_OF).output


def test_future_runs_do_not_create_a_source(tmp_path: Path) -> None:
    store = JanusStore(tmp_path / "janus.db")
    _run_row(
        store,
        "future",
        "future",
        "2026-03-01T00:00:00+00:00",
        "2026-03-01T01:00:00+00:00",
        "completed",
        fetched=1,
    )
    result = _invoke(tmp_path / "janus.db", "--as-of", AS_OF)

    assert result.exit_code == 3, result.output
    assert "no sources at or before 2026-02-10T00:00:00Z" in result.output


def test_naive_as_of_is_rejected(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(path, "--as-of", "2026-02-10T00:00:00")

    assert result.exit_code == 2, result.output
    assert "must include a timezone offset" in result.output


def test_adapter_health_contract_is_unchanged() -> None:
    assert RSSSource([]).health() == {"name": "rss", "status": "unconfigured"}
