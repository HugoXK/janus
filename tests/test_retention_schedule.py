from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.retention import RetentionRule
from janus.memory.retention_schedule import (
    DEFAULT_SCHEDULE_PATH,
    RetentionSchedule,
    RetentionScheduleError,
    load_schedule,
    run_scheduled_retention,
)
from janus.memory.store import JanusStore

runner = CliRunner()
AS_OF = datetime(2026, 2, 1, tzinfo=timezone.utc)


def _obs(
    obs_id: str,
    *,
    source: str = "rss",
    kind: ObservationKind = ObservationKind.news,
    published_at: datetime | None = None,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id="ACME",
        kind=kind,
        source=source,
        published_at=published_at or AS_OF,
        value={"title": obs_id},
        raw_hash=f"hash:{obs_id}",
    )


def _schedule(**overrides) -> RetentionSchedule:
    values = {
        "at": "03:30",
        "timezone": "UTC",
        "rules": (RetentionRule(source="rss", kind="news", max_age_days=365),),
        "default_max_age_days": None,
        "source": "test",
    }
    values.update(overrides)
    return RetentionSchedule(**values)


def _runs(caplog) -> list[dict]:
    return [
        record.janus
        for record in caplog.records
        if hasattr(record, "janus") and record.janus.get("event") == "retention_run"
    ]


def test_default_schedule_file_parses() -> None:
    schedule = load_schedule(Path(DEFAULT_SCHEDULE_PATH))

    assert (schedule.hour, schedule.minute) == (3, 30)
    assert schedule.timezone == "UTC"
    assert {(rule.source, rule.kind) for rule in schedule.rules} == {
        ("tiingo", "price"),
        ("rss", "news"),
    }
    assert schedule.default_max_age_days is None
    assert schedule.policy().max_age_for(_obs("a")) == 365


def test_schedule_rejects_a_time_that_is_not_hh_mm() -> None:
    with pytest.raises(RetentionScheduleError, match="HH:MM"):
        _schedule(at="3:30")

    with pytest.raises(RetentionScheduleError, match="HH:MM"):
        _schedule(at="24:00")

    with pytest.raises(RetentionScheduleError, match="HH:MM"):
        _schedule(at="03:30\n")


def test_schedule_rejects_an_unknown_timezone() -> None:
    with pytest.raises(RetentionScheduleError, match="unknown retention.timezone"):
        _schedule(timezone="Mars/Olympus")


def test_load_schedule_names_the_missing_rule_key(tmp_path: Path) -> None:
    path = tmp_path / "schedule.toml"
    path.write_text(
        '[retention]\nat = "03:30"\ntimezone = "UTC"\n'
        '[[retention.rules]]\nsource = "rss"\nkind = "news"\n',
        encoding="utf-8",
    )

    with pytest.raises(RetentionScheduleError) as excinfo:
        load_schedule(path)

    message = str(excinfo.value)
    assert "retention.rules[0]" in message
    assert "days" in message


def test_run_deletes_only_expired_rows_and_logs_one_line(caplog) -> None:
    caplog.set_level(logging.INFO, logger="janus")
    store = JanusStore(":memory:")
    store.insert_observation(
        _obs("old", published_at=AS_OF - timedelta(days=400))
    )
    store.insert_observation(
        _obs(
            "price",
            source="tiingo",
            kind=ObservationKind.price,
            published_at=AS_OF - timedelta(days=400),
        )
    )

    result = run_scheduled_retention(store, schedule=_schedule(), now=AS_OF)

    assert (result.scanned, result.deleted, result.kept) == (2, 1, 1)
    assert result.deleted_ids == ("old",)
    assert result.by_source == {"rss": 1}
    remaining = store.connection.execute("SELECT id FROM observation").fetchall()
    assert [row["id"] for row in remaining] == ["price"]

    runs = _runs(caplog)
    assert len(runs) == 1
    run = runs[0]
    assert run["scanned"] == 2
    assert run["deleted"] == 1
    assert run["kept"] == 1
    assert run["by_source"] == {"rss": 1}
    assert run["skipped"] == 1
    assert run["skipped_ids"] == ["price"]
    assert run["schedule"] == "03:30"
    assert run["timezone"] == "UTC"
    assert run["dry_run"] is False


def test_run_refuses_a_policy_that_cannot_age_anything() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(
        _obs("old", published_at=AS_OF - timedelta(days=400))
    )
    schedule = _schedule(rules=(), default_max_age_days=None)

    with pytest.raises(RetentionScheduleError) as excinfo:
        run_scheduled_retention(store, schedule=schedule, now=AS_OF)

    message = str(excinfo.value)
    assert "--rule" in message
    assert "--default-days" in message
    rows = store.connection.execute("SELECT COUNT(*) AS n FROM observation").fetchone()
    assert rows["n"] == 1


def test_dry_run_reports_the_same_counts_and_deletes_nothing(caplog) -> None:
    caplog.set_level(logging.INFO, logger="janus")
    store = JanusStore(":memory:")
    store.insert_observation(
        _obs("old", published_at=AS_OF - timedelta(days=400))
    )

    result = run_scheduled_retention(
        store, schedule=_schedule(), now=AS_OF, dry_run=True
    )

    assert (result.deleted, result.kept, result.dry_run) == (1, 0, True)
    rows = store.connection.execute("SELECT COUNT(*) AS n FROM observation").fetchone()
    assert rows["n"] == 1
    assert _runs(caplog)[0]["dry_run"] is True


def test_run_rejects_a_naive_run_instant() -> None:
    store = JanusStore(":memory:")

    with pytest.raises(ValueError, match="timezone-aware"):
        run_scheduled_retention(
            store, schedule=_schedule(), now=datetime(2026, 2, 1)
        )


def _write_schedule(
    path: Path,
    *,
    at: str = "03:30",
    days: int = 365,
    default_days: str | None = None,
) -> None:
    body = f'[retention]\nat = "{at}"\ntimezone = "UTC"\n'
    if default_days is not None:
        body += f"default_days = {default_days}\n"
    body += f'[[retention.rules]]\nsource = "rss"\nkind = "news"\ndays = {days}\n'
    path.write_text(body, encoding="utf-8")


def test_cli_run_applies_the_schedule_file(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "janus.db"
    schedule = tmp_path / "schedule.toml"
    _write_schedule(schedule)
    store = JanusStore(db)
    store.insert_observation(
        _obs("old", published_at=AS_OF - timedelta(days=400))
    )
    store.insert_observation(
        _obs("new", published_at=AS_OF - timedelta(days=5))
    )
    store.close()
    monkeypatch.setenv("JANUS_DB", str(db))

    result = runner.invoke(
        app,
        [
            "retention",
            "run",
            "--schedule",
            str(schedule),
            "--as-of",
            "2026-02-01T00:00:00+00:00",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert (payload["deleted"], payload["kept"], payload["dry_run"]) == (1, 1, False)
    assert payload["deleted_ids"] == ["old"]


def test_cli_run_exits_one_on_a_bad_schedule(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "janus.db"
    schedule = tmp_path / "schedule.toml"
    _write_schedule(schedule, at="3:30")
    monkeypatch.setenv("JANUS_DB", str(db))

    result = runner.invoke(
        app, ["retention", "run", "--schedule", str(schedule)]
    )

    assert result.exit_code == 1
    assert "HH:MM" in result.stderr


def test_cli_run_keeps_the_file_rules_when_only_the_default_is_overridden(
    tmp_path: Path, monkeypatch
) -> None:
    """--default-days overrides the fallback only; the file's rules stay in force."""

    db = tmp_path / "janus.db"
    schedule = tmp_path / "schedule.toml"
    _write_schedule(schedule, days=2555)
    store = JanusStore(db)
    store.insert_observation(
        _obs("keepme", published_at=AS_OF - timedelta(days=400))
    )
    store.close()
    monkeypatch.setenv("JANUS_DB", str(db))

    result = runner.invoke(
        app,
        [
            "retention",
            "run",
            "--schedule",
            str(schedule),
            "--as-of",
            "2026-02-01T00:00:00+00:00",
            "--default-days",
            "365",
            "--dry-run",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert (payload["deleted"], payload["kept"], payload["dry_run"]) == (0, 1, True)
    assert payload["deleted_ids"] == []


@pytest.mark.parametrize("default", ['"365"', "365.5", "true", "false"])
def test_load_schedule_rejects_a_non_integer_default_days(
    tmp_path: Path, default: str
) -> None:
    path = tmp_path / "schedule.toml"
    _write_schedule(path, default_days=default)

    with pytest.raises(RetentionScheduleError) as excinfo:
        load_schedule(path)

    message = str(excinfo.value)
    assert "default_days" in message
    assert "integer" in message


def test_cli_run_exits_one_on_a_non_integer_default_days(
    tmp_path: Path, monkeypatch
) -> None:
    db = tmp_path / "janus.db"
    schedule = tmp_path / "schedule.toml"
    _write_schedule(schedule, default_days='"365"')
    monkeypatch.setenv("JANUS_DB", str(db))

    result = runner.invoke(
        app, ["retention", "run", "--schedule", str(schedule)]
    )

    assert result.exit_code == 1
    assert "default_days" in result.stderr
    assert "integer" in result.stderr


def _write_rule(path: Path, rules: str) -> None:
    path.write_text(
        f'[retention]\nat = "03:30"\ntimezone = "UTC"\n{rules}', encoding="utf-8"
    )


def test_load_schedule_rejects_a_non_string_rule_source(tmp_path: Path) -> None:
    path = tmp_path / "schedule.toml"
    _write_rule(
        path, '[[retention.rules]]\nsource = 3\nkind = "news"\ndays = 30\n'
    )

    with pytest.raises(RetentionScheduleError) as excinfo:
        load_schedule(path)

    message = str(excinfo.value)
    assert "retention.rules[0]" in message
    assert "source" in message
    assert "3" in message


@pytest.mark.parametrize("kind", ["3", "3.5", "true"])
def test_load_schedule_rejects_a_non_string_rule_kind(
    tmp_path: Path, kind: str
) -> None:
    path = tmp_path / "schedule.toml"
    _write_rule(
        path, f'[[retention.rules]]\nsource = "rss"\nkind = {kind}\ndays = 30\n'
    )

    with pytest.raises(RetentionScheduleError) as excinfo:
        load_schedule(path)

    message = str(excinfo.value)
    assert "retention.rules[0]" in message
    assert "kind" in message
    assert "string" in message


def test_load_schedule_rejects_a_kind_that_is_not_an_observation_kind(
    tmp_path: Path,
) -> None:
    path = tmp_path / "schedule.toml"
    _write_rule(
        path, '[[retention.rules]]\nsource = "rss"\nkind = "News"\ndays = 30\n'
    )

    with pytest.raises(RetentionScheduleError) as excinfo:
        load_schedule(path)

    message = str(excinfo.value)
    assert "retention.rules[0]" in message
    assert "kind" in message
    assert "News" in message
    assert "news" in message


def test_load_schedule_names_the_offending_rule_index(tmp_path: Path) -> None:
    path = tmp_path / "schedule.toml"
    _write_rule(
        path,
        '[[retention.rules]]\nsource = "rss"\nkind = "news"\ndays = 30\n'
        '[[retention.rules]]\nsource = "rss"\nkind = "News"\ndays = 30\n',
    )

    with pytest.raises(RetentionScheduleError) as excinfo:
        load_schedule(path)

    assert "retention.rules[1]" in str(excinfo.value)


def test_load_schedule_keeps_the_documented_wildcard_kind(tmp_path: Path) -> None:
    path = tmp_path / "schedule.toml"
    _write_rule(
        path, '[[retention.rules]]\nsource = "rss"\nkind = "*"\ndays = 30\n'
    )

    schedule = load_schedule(path)

    assert schedule.rules[0].kind == "*"
    assert schedule.rules[0].matches(_obs("a", kind=ObservationKind.price)) is True
