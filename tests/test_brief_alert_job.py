"""The scheduled thesis-alert job (#441).

The engine is the contract: `evaluate_alerts` decides what fires and in what
order, `record_alerts` advances `alert_state` idempotently, and this job only
turns three validated keys into `AlertRule`s and renders one document. The tests
below check the three seams that are actually the job's: the config contract, the
document shape (the engine's counters, not this job's), and the store effect
(`recorded`, which never enters the document).

The fixture's filing is three days old so these tests exercise the document
shape without the cooldown arguing with them; the replay cases that matter are
in `tests/test_brief_alert_replay.py`, which puts the event *inside* the
default one-day cooldown on purpose (`#535`) and pins both the byte-identical
replay and the cooldown that still applies one minute later.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from janus.brief import alert_job
from janus.brief.schedule import (
    BriefRunError,
    BriefSchedule,
    BriefScheduleError,
    load_brief_schedule,
    run_scheduled_brief,
)
from janus.cli import app
from janus.memory.alerts import ALERT_KINDS
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from typer.testing import CliRunner

runner = CliRunner()

NOW = datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc)

_CONFIG = """[brief]
at = "07:30"
timezone = "America/New_York"
entities = ["ACME"]
output_dir = "{out}"
log = "{log}"
job = "thesis-alert"
"""


def _config(tmp_path: Path, *, extra: str = "", job: str = "thesis-alert") -> Path:
    path = tmp_path / "brief.toml"
    body = _CONFIG.format(out=tmp_path / "out", log=tmp_path / "out" / "run.log")
    if job != "thesis-alert":
        body = body.replace('job = "thesis-alert"', f'job = "{job}"')
    path.write_text(body + extra, encoding="utf-8")
    return path


def _schedule(tmp_path: Path, **overrides) -> BriefSchedule:
    values = dict(
        at="07:30",
        timezone="America/New_York",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
        job="thesis-alert",
    )
    values.update(overrides)
    return BriefSchedule(**values)


def _store(*, published_at: datetime | None = NOW - timedelta(days=3)) -> JanusStore:
    store = JanusStore(":memory:")
    if published_at is not None:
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


def test_the_config_accepts_the_job_and_its_defaults(tmp_path: Path) -> None:
    schedule = load_brief_schedule(_config(tmp_path))

    assert schedule.job == "thesis-alert"
    assert schedule.alert_kinds == ALERT_KINDS
    assert schedule.alert_cooldown_minutes == 1440
    assert schedule.alert_min_severity == 0.0
    summary = schedule.summary()
    assert summary["job"] == "thesis-alert"
    assert summary["entities"] == ["ACME"]
    assert summary["alert_kinds"] == list(ALERT_KINDS)


@pytest.mark.parametrize(
    "line",
    [
        'alert_kinds = ["alerts"]',
        'alert_kinds = ["filing", "filing"]',
        "alert_kinds = []",
        'alert_kinds = "filing"',
        'alert_kinds = [1]',
    ],
)
def test_the_kinds_list_is_checked_against_the_engine(tmp_path: Path, line: str) -> None:
    with pytest.raises(BriefScheduleError) as excinfo:
        load_brief_schedule(_config(tmp_path, extra=line + "\n"))

    message = str(excinfo.value)
    assert str(tmp_path / "brief.toml") in message
    assert "alert_kinds" in message


@pytest.mark.parametrize(
    "line",
    [
        "alert_cooldown_minutes = true",
        "alert_cooldown_minutes = -1",
        "alert_cooldown_minutes = 10081",
        "alert_cooldown_minutes = 1.5",
        "alert_min_severity = nan",
        "alert_min_severity = inf",
        "alert_min_severity = 1.5",
        'alert_min_severity = "high"',
    ],
)
def test_the_rule_knobs_are_refused_out_of_range(tmp_path: Path, line: str) -> None:
    with pytest.raises(BriefScheduleError) as excinfo:
        load_brief_schedule(_config(tmp_path, extra=line + "\n"))

    assert "brief." in str(excinfo.value)


def test_entities_are_required_for_the_alert_job(tmp_path: Path) -> None:
    path = _config(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8").replace('entities = ["ACME"]\n', ""),
        encoding="utf-8",
    )

    with pytest.raises(BriefScheduleError, match="missing 'entities'"):
        load_brief_schedule(path)


def test_alert_keys_are_refused_under_a_brief(tmp_path: Path) -> None:
    with pytest.raises(BriefScheduleError, match="not used by job brief"):
        load_brief_schedule(
            _config(tmp_path, job="brief", extra='alert_kinds = ["filing"]\n')
        )


def test_the_document_carries_the_engine_counters_and_order(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)
    store = _store()

    run = run_scheduled_brief(store, schedule=schedule, now=NOW)

    assert run.output.name == "alerts-20260504T120000Z.json"
    document = json.loads(run.output.read_text(encoding="utf-8"))
    assert set(document) == {"as_of", "job", "rules", "alerts", "counts"}
    assert document["as_of"] == "2026-05-04T12:00:00Z"
    assert document["job"] == "thesis-alert"
    assert [rule["kind"] for rule in document["rules"]] == list(ALERT_KINDS)
    assert document["rules"][0]["entities"] == ["ACME"]
    assert document["rules"][0]["cooldown_seconds"] == 1440 * 60
    assert document["rules"][0]["min_severity"] == 0.0
    assert [alert["kind"] for alert in document["alerts"]] == ["filing"]
    assert document["alerts"][0]["entity_id"] == "ACME"
    assert document["alerts"][0]["citations"] == ["filing-1"]
    assert document["counts"] == {
        "alerts": 1,
        "skipped_no_citation": 0,
        "suppressed_by_cooldown": 0,
    }


def test_a_replay_records_nothing_and_reproduces_the_document(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)
    store = _store()

    first = run_scheduled_brief(store, schedule=schedule, now=NOW)
    first_document = first.output.read_text(encoding="utf-8")
    second = run_scheduled_brief(store, schedule=schedule, now=NOW)
    second_document = second.output.read_text(encoding="utf-8")

    assert first_document == second_document
    lines = [json.loads(line) for line in schedule.log_path.read_text().splitlines()]
    assert [line["recorded"] for line in lines] == [1, 0]
    assert [line["alerts"] for line in lines] == [1, 1]


def test_an_empty_batch_is_a_result(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)

    run = run_scheduled_brief(JanusStore(":memory:"), schedule=schedule, now=NOW)

    document = json.loads(run.output.read_text(encoding="utf-8"))
    assert document["alerts"] == []
    assert document["counts"] == {
        "alerts": 0,
        "skipped_no_citation": 0,
        "suppressed_by_cooldown": 0,
    }
    line = json.loads(schedule.log_path.read_text().splitlines()[0])
    assert line["status"] == "ok"
    assert line["recorded"] == 0


def test_the_cooldown_suppresses_a_second_event_inside_it(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)
    store = _store(published_at=NOW - timedelta(minutes=10))

    run_scheduled_brief(store, schedule=schedule, now=NOW)
    later = run_scheduled_brief(store, schedule=schedule, now=NOW + timedelta(minutes=1))

    document = json.loads(later.output.read_text(encoding="utf-8"))
    assert document["alerts"] == []
    assert document["counts"]["suppressed_by_cooldown"] == 1
    lines = [json.loads(line) for line in schedule.log_path.read_text().splitlines()]
    assert lines[-1]["recorded"] == 0
    assert lines[-1]["suppressed"] == 1


def test_a_failure_is_typed_and_logged(tmp_path: Path, monkeypatch) -> None:
    schedule = _schedule(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("engine exploded\nsecond line")

    monkeypatch.setattr(alert_job, "evaluate_alerts", boom)

    with pytest.raises(BriefRunError, match="thesis-alert run failed: engine exploded second line"):
        run_scheduled_brief(_store(), schedule=schedule, now=NOW)

    line = json.loads(schedule.log_path.read_text().splitlines()[0])
    assert line["status"] == "failed"
    assert line["job"] == "thesis-alert"
    assert line["error"] == "engine exploded second line"


def test_the_cli_overrides_the_declared_job(tmp_path: Path, monkeypatch) -> None:
    path = _config(tmp_path, job="brief")
    db = tmp_path / "janus.db"
    JanusStore(str(db)).close()
    monkeypatch.setenv("JANUS_DB", str(db))

    result = runner.invoke(
        app,
        ["briefs", "run", "--schedule", str(path), "--job", "thesis-alert"],
    )

    assert result.exit_code == 0, result.output
    assert "thesis-alert run as_of=" in result.output
    assert list((tmp_path / "out").glob("alerts-*.json"))


def test_the_cli_refuses_an_unknown_job(tmp_path: Path) -> None:
    path = _config(tmp_path)

    result = runner.invoke(
        app, ["briefs", "run", "--schedule", str(path), "--job", "alerts"]
    )

    assert result.exit_code == 2
    assert "thesis-alert" in result.output
