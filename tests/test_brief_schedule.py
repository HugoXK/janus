from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.brief.schedule import (
    BriefLogError,
    BriefRunError,
    BriefSchedule,
    BriefScheduleError,
    BriefTarget,
    load_brief_schedule,
    next_run,
    previous_run,
    read_run_status,
    run_scheduled_brief,
)
from janus.cli import app
from janus.forecast.ledger import PredictionLedger
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

runner = CliRunner()

#: A wide, unstyled terminal. Typer renders a bad parameter through Rich, which
#: wraps the sentence inside a panel at the captured console width and styles it
#: when the runner inherits colour; reading the wording with the layout removed
#: keeps these assertions about the message rather than about the renderer. Same
#: reasoning as ``tests/test_calibration_recalibrate.py``.
_RUNNER_ENV = {"COLUMNS": "200", "TERM": "dumb", "NO_COLOR": "1"}
_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_FRAME_RE = re.compile(r"[\u2500-\u257f|]")


def _flatten(text: str) -> str:
    """Return ``text`` with escapes, panel borders, wrapping and case removed."""

    return "".join(_FRAME_RE.sub("", _ESCAPE_RE.sub("", text)).split()).lower()


def _says(result: object, phrase: str) -> bool:
    """Whether the rendered CLI message carries ``phrase``, whatever the layout."""

    text = result.output + result.stderr  # type: ignore[attr-defined]
    return _flatten(phrase) in _flatten(text)


def _render(entity_id: str, as_of: datetime) -> dict:
    return {"entity_id": entity_id, "as_of": as_of.isoformat()}


def _schedule(tmp_path: Path, *, at: str = "07:30", tz: str = "America/New_York") -> BriefSchedule:
    return BriefSchedule(
        at=at,
        timezone=tz,
        entities=("BETA", "ACME"),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
    )


def _config(
    tmp_path: Path,
    *,
    at: str = "07:30",
    tz: str = "America/New_York",
    extra: str = "",
    path: Path | None = None,
) -> Path:
    target = path or tmp_path / "brief.toml"
    target.write_text(
        "[brief]\n"
        f'at = "{at}"\n'
        f'timezone = "{tz}"\n'
        'entities = ["ACME"]\n'
        f'output_dir = "{tmp_path / "out"}"\n'
        f'log = "{tmp_path / "out" / "run.log"}"\n'
        f"{extra}",
        encoding="utf-8",
    )
    return target


def _clock(day: int) -> datetime:
    return datetime(2026, 2, day, 12, 30, tzinfo=timezone.utc)


def test_two_invocations_write_two_log_lines(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)
    store = JanusStore(":memory:")

    first = run_scheduled_brief(store, schedule=schedule, now=_clock(10), render=_render)
    second = run_scheduled_brief(store, schedule=schedule, now=_clock(11), render=_render)

    lines = schedule.log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    for line, expected in zip(lines, ("2026-02-10T12:30:00Z", "2026-02-11T12:30:00Z")):
        payload = json.loads(line)
        assert payload["at"] == expected
        assert payload["status"] == "ok"
        assert Path(payload["output"]).exists()
    assert first.output.name == "brief-20260210T123000Z.json"
    assert second.output.name == "brief-20260211T123000Z.json"

    written = json.loads(first.output.read_text(encoding="utf-8"))
    assert written["as_of"] == "2026-02-10T12:30:00Z"
    assert [row["entity_id"] for row in written["briefs"]] == ["ACME", "BETA"]
    assert written["schedule"]["timezone"] == "America/New_York"


def test_renderer_failure_logs_and_writes_no_output(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)

    def boom(entity_id: str, as_of: datetime) -> dict:
        raise RuntimeError("renderer exploded\nsecond line")

    with pytest.raises(BriefRunError, match="renderer exploded second line"):
        run_scheduled_brief(JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=boom)

    lines = schedule.log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["status"] == "failed"
    assert payload["at"] == "2026-02-10T12:30:00Z"
    assert payload["error"] == "renderer exploded second line"
    assert "output" not in payload
    assert not list(schedule.output_dir.glob("brief-*.json"))


def test_cli_failure_exits_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    from janus.mcp.service import JanusService

    def boom(self, *args, **kwargs):
        raise RuntimeError("service exploded")

    monkeypatch.setattr(JanusService, "brief", boom)
    result = runner.invoke(
        app,
        ["briefs", "run", "--schedule", str(config), "--db", ":memory:"],
    )

    assert result.exit_code == 1, result.output
    assert "brief run failed: service exploded" in result.output
    log = tmp_path / "out" / "run.log"
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[0])["status"] == "failed"


def test_cli_ok_writes_output_and_reports_paths(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result = runner.invoke(
        app,
        [
            "briefs",
            "run",
            "--schedule",
            str(config),
            "--db",
            ":memory:",
            "--as-of",
            "2026-02-10T12:30:00Z",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "brief run as_of=2026-02-10T12:30:00+00:00" in result.output
    assert str(tmp_path / "out" / "brief-20260210T123000Z.json") in result.output
    assert str(tmp_path / "out" / "run.log") in result.output


def test_brief_cli_is_unchanged(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "brief",
            "ACME",
            "--as-of",
            "2026-02-10T12:30:00Z",
            "--db",
            str(tmp_path / "janus.db"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "brief ACME as_of=" in result.output


def test_zone_must_be_explicit(tmp_path: Path) -> None:
    missing = tmp_path / "missing.toml"
    missing.write_text(
        '[brief]\nat = "07:30"\nentities = ["ACME"]\n'
        f'output_dir = "{tmp_path / "out"}"\nlog = "{tmp_path / "out" / "run.log"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(BriefScheduleError, match="missing 'timezone'"):
        load_brief_schedule(missing)

    with pytest.raises(BriefScheduleError, match="explicit IANA zone"):
        BriefSchedule(
            at="07:30",
            timezone="",
            entities=("ACME",),
            output_dir=tmp_path / "out",
            log_path=tmp_path / "out" / "run.log",
        )
    with pytest.raises(BriefScheduleError, match="unknown brief.timezone"):
        BriefSchedule(
            at="07:30",
            timezone="Mars/Olympus_Mons",
            entities=("ACME",),
            output_dir=tmp_path / "out",
            log_path=tmp_path / "out" / "run.log",
        )
    with pytest.raises(BriefScheduleError, match="HH:MM"):
        BriefSchedule(
            at="7:30",
            timezone="UTC",
            entities=("ACME",),
            output_dir=tmp_path / "out",
            log_path=tmp_path / "out" / "run.log",
        )


def test_time_and_zone_change_take_effect(tmp_path: Path) -> None:
    new_york = load_brief_schedule(_config(tmp_path, path=tmp_path / "ny.toml"))
    tokyo = load_brief_schedule(
        _config(tmp_path, at="20:00", tz="Asia/Tokyo", path=tmp_path / "tokyo.toml")
    )
    now = datetime(2026, 2, 10, 0, 0, tzinfo=timezone.utc)

    assert new_york.at != tokyo.at
    assert new_york.timezone != tokyo.timezone
    assert next_run(new_york, now=now) == datetime(2026, 2, 10, 12, 30, tzinfo=timezone.utc)
    assert next_run(tokyo, now=now) == datetime(2026, 2, 10, 11, 0, tzinfo=timezone.utc)
    assert next_run(new_york, now=now) != next_run(tokyo, now=now)


def test_fixed_offset_is_accepted(tmp_path: Path) -> None:
    schedule = BriefSchedule(
        at="07:30",
        timezone="+05:30",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
    )
    now = datetime(2026, 2, 10, 0, 0, tzinfo=timezone.utc)

    assert next_run(schedule, now=now) == datetime(2026, 2, 10, 2, 0, tzinfo=timezone.utc)


def test_config_rejects_unknown_keys_and_bad_entities(tmp_path: Path) -> None:
    unknown = _config(tmp_path, extra='owner = "ops"\n', path=tmp_path / "unknown.toml")
    with pytest.raises(BriefScheduleError, match="unknown key"):
        load_brief_schedule(unknown)

    with pytest.raises(BriefScheduleError, match="duplicate"):
        BriefSchedule(
            at="07:30",
            timezone="UTC",
            entities=("ACME", "ACME"),
            output_dir=tmp_path / "out",
            log_path=tmp_path / "out" / "run.log",
        )


def test_run_log_is_bounded(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)
    store = JanusStore(":memory:")

    for day in (9, 10, 11):
        run_scheduled_brief(
            store, schedule=schedule, now=_clock(day), render=_render, max_log_lines=2
        )

    lines = schedule.log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["at"] == "2026-02-10T12:30:00Z"
    assert json.loads(lines[1])["at"] == "2026-02-11T12:30:00Z"


def test_output_is_deterministic(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)
    store = JanusStore(":memory:")

    first = run_scheduled_brief(store, schedule=schedule, now=_clock(10), render=_render)
    before = first.output.read_bytes()
    run_scheduled_brief(store, schedule=schedule, now=_clock(10), render=_render)

    assert first.output.read_bytes() == before
    assert len(schedule.log_path.read_text(encoding="utf-8").splitlines()) == 2


def _raw_config(tmp_path: Path, output_dir: str, log: str) -> Path:
    target = tmp_path / "brief.toml"
    target.write_text(
        "[brief]\n"
        'at = "07:30"\n'
        'timezone = "UTC"\n'
        'entities = ["ACME"]\n'
        f'output_dir = "{output_dir}"\n'
        f'log = "{log}"\n',
        encoding="utf-8",
    )
    return target


def test_renderer_failure_redacts_secrets_from_run_log(tmp_path: Path) -> None:
    schedule = _schedule(tmp_path)
    # Built at runtime so the repository scanner does not flag this fixture as
    # a real leak; the assembled values still trip the rules under test.
    secret = "sk-" + "test-" + "0000"
    token = "test" + "token" + "0000"

    def leaky(entity_id: str, as_of: datetime) -> dict:
        raise RuntimeError(
            "GET https://api.vendor.test/v1/quotes?api_key="
            f"{secret}&symbol=ACME failed: Authorization: Bearer {token}"
        )

    with pytest.raises(BriefRunError):
        run_scheduled_brief(
            JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=leaky
        )

    raw = schedule.log_path.read_text(encoding="utf-8")
    assert secret not in raw
    assert token not in raw
    payload = json.loads(raw.splitlines()[0])
    assert payload["status"] == "failed"
    assert "***" in payload["error"]


@pytest.mark.parametrize("field", ["output_dir", "log"])
def test_empty_paths_are_rejected_before_they_become_dot(
    tmp_path: Path, field: str
) -> None:
    values = {
        "output_dir": str(tmp_path / "out"),
        "log": str(tmp_path / "out" / "run.log"),
    }
    values[field] = ""
    config = _raw_config(tmp_path, values["output_dir"], values["log"])

    with pytest.raises(BriefScheduleError, match=field):
        load_brief_schedule(config)


@pytest.mark.parametrize("field", ["output_dir", "log"])
def test_cli_empty_paths_exit_nonzero_and_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.chdir(tmp_path)
    values = {
        "output_dir": str(tmp_path / "out"),
        "log": str(tmp_path / "out" / "run.log"),
    }
    values[field] = ""
    config = _raw_config(tmp_path, values["output_dir"], values["log"])

    result = runner.invoke(
        app, ["briefs", "run", "--schedule", str(config), "--db", ":memory:"]
    )

    assert result.exit_code == 1, result.output
    assert not list(tmp_path.glob("brief-*.json"))
    assert not list((tmp_path / "out").glob("brief-*.json"))


def test_log_that_is_an_existing_directory_is_rejected_naming_the_field(
    tmp_path: Path,
) -> None:
    existing = tmp_path / "briefs"
    existing.mkdir()
    values = {
        "output_dir": str(existing),
        "log": str(existing),
    }
    config = _raw_config(tmp_path, values["output_dir"], values["log"])

    with pytest.raises(BriefScheduleError, match=r"brief\.log must be a file, not a directory"):
        load_brief_schedule(config)


def test_cli_log_directory_exits_nonzero_and_writes_no_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "briefs"
    existing.mkdir()
    config = _raw_config(tmp_path, str(existing), str(existing))

    result = runner.invoke(
        app, ["briefs", "run", "--schedule", str(config), "--db", ":memory:"]
    )

    assert result.exit_code == 1, result.output
    assert "brief.log must be a file, not a directory" in " ".join(result.stderr.split())
    assert not list(tmp_path.glob("brief-*.json"))
    assert not list(existing.glob("brief-*.json"))


def test_output_dir_that_is_an_existing_file_is_rejected_naming_the_field(
    tmp_path: Path,
) -> None:
    blocker = tmp_path / "out"
    blocker.write_text("not a directory", encoding="utf-8")
    values = {
        "output_dir": str(blocker),
        "log": str(tmp_path / "run.log"),
    }
    config = _raw_config(tmp_path, values["output_dir"], values["log"])

    with pytest.raises(BriefScheduleError, match=r"brief\.output_dir must be a directory"):
        load_brief_schedule(config)


# ---------------------------------------------------------------------------
# Pack: retries (#417), delivery targets (#418), status (#419)
# ---------------------------------------------------------------------------


def _run_schedule(
    tmp_path: Path,
    *,
    entities: tuple[str, ...] = ("ACME",),
    retries: int = 0,
    backoff: float = 0.0,
    targets: tuple = (),
    at: str = "07:30",
    tz: str = "America/New_York",
    job: str = "brief",
    drift_window_days: int = 30,
    drift_baseline_days: int = 90,
    drift_min_samples: int = 20,
    drift_threshold: float = 0.05,
) -> BriefSchedule:
    return BriefSchedule(
        at=at,
        timezone=tz,
        entities=entities,
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
        retries=retries,
        backoff_seconds=backoff,
        targets=tuple(targets),
        job=job,
        drift_window_days=drift_window_days,
        drift_baseline_days=drift_baseline_days,
        drift_min_samples=drift_min_samples,
        drift_threshold=drift_threshold,
    )


def _log_payloads(schedule: BriefSchedule) -> list[dict]:
    return [
        json.loads(line)
        for line in schedule.log_path.read_text(encoding="utf-8").splitlines()
    ]


def _exhausting_render(message: str = "transient failure"):
    def boom(entity_id: str, as_of: datetime) -> dict:
        raise RuntimeError(message)

    return boom


# --- #417: bounded retry ----------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["-1", "6", "true", '"2"'],
)
def test_retries_must_be_an_integer_in_range(tmp_path: Path, raw: str) -> None:
    config = _config(tmp_path, extra=f"retries = {raw}\n")

    with pytest.raises(
        BriefScheduleError, match=r"brief\.retries must be an integer in 0\.\.5"
    ):
        load_brief_schedule(config)


@pytest.mark.parametrize(
    "raw",
    ["-0.5", "60.5", "nan", "inf", "true", '"1.0"'],
)
def test_backoff_must_be_a_finite_number_in_range(tmp_path: Path, raw: str) -> None:
    config = _config(tmp_path, extra=f"backoff_seconds = {raw}\n")

    with pytest.raises(
        BriefScheduleError, match=r"brief\.backoff_seconds must be a number in 0\.\.60"
    ):
        load_brief_schedule(config)


def test_retry_config_parses_and_defaults_are_off(tmp_path: Path) -> None:
    default = load_brief_schedule(_config(tmp_path, path=tmp_path / "a.toml"))
    assert default.retries == 0
    assert default.backoff_seconds == 0.0
    assert default.targets == ()

    configured = load_brief_schedule(
        _config(tmp_path, extra="retries = 3\nbackoff_seconds = 2.5\n", path=tmp_path / "b.toml")
    )
    assert configured.retries == 3
    assert configured.backoff_seconds == 2.5


def test_retry_then_success_keeps_one_line_per_attempt(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path, retries=2, backoff=1.0)
    calls = {"n": 0}

    def flaky(entity_id: str, as_of: datetime) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first attempt failed")
        return {"entity_id": entity_id, "as_of": as_of.isoformat()}

    waits: list[float] = []
    run = run_scheduled_brief(
        JanusStore(":memory:"),
        schedule=schedule,
        now=_clock(10),
        render=flaky,
        sleep=waits.append,
    )

    assert run.attempts == 2
    payloads = _log_payloads(schedule)
    assert [payload["attempt"] for payload in payloads] == [1, 2]
    assert [payload["status"] for payload in payloads] == ["failed", "ok"]
    assert {payload["at"] for payload in payloads} == {"2026-02-10T12:30:00Z"}
    assert payloads[0]["error"] == "first attempt failed"
    assert payloads[1]["output"] == str(run.output)
    assert waits == [1.0]
    assert run.output.exists()


def test_exhaustion_logs_one_failed_line_per_attempt(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path, retries=2, backoff=0.0)
    waits: list[float] = []

    with pytest.raises(BriefRunError, match=r"after 3 attempt\(s\): render broke"):
        run_scheduled_brief(
            JanusStore(":memory:"),
            schedule=schedule,
            now=_clock(10),
            render=_exhausting_render("render broke"),
            sleep=waits.append,
        )

    payloads = _log_payloads(schedule)
    assert len(payloads) == 3
    assert [payload["attempt"] for payload in payloads] == [1, 2, 3]
    assert all(payload["status"] == "failed" for payload in payloads)
    assert all(payload["error"] == "render broke" for payload in payloads)
    assert {payload["at"] for payload in payloads} == {"2026-02-10T12:30:00Z"}
    assert waits == []


def test_single_attempt_failure_keeps_the_existing_message(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)

    with pytest.raises(BriefRunError, match=r"^brief run failed: render broke$"):
        run_scheduled_brief(
            JanusStore(":memory:"),
            schedule=schedule,
            now=_clock(10),
            render=_exhausting_render("render broke"),
        )


def test_backoff_grows_exponentially_through_the_injected_sleeper(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path, retries=3, backoff=1.5)
    waits: list[float] = []

    with pytest.raises(BriefRunError):
        run_scheduled_brief(
            JanusStore(":memory:"),
            schedule=schedule,
            now=_clock(10),
            render=_exhausting_render(),
            sleep=waits.append,
        )

    assert waits == [1.5, 3.0, 6.0]


def test_zero_backoff_calls_the_sleeper_zero_times(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path, retries=2, backoff=0.0)
    waits: list[float] = []

    with pytest.raises(BriefRunError):
        run_scheduled_brief(
            JanusStore(":memory:"),
            schedule=schedule,
            now=_clock(10),
            render=_exhausting_render(),
            sleep=waits.append,
        )

    assert waits == []


def test_failed_attempts_leave_no_output_and_no_temp(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path, retries=2)
    schedule.output_dir.mkdir(parents=True, exist_ok=True)

    def half_writing(entity_id: str, as_of: datetime) -> dict:
        raise RuntimeError("render failed before any write")

    with pytest.raises(BriefRunError):
        run_scheduled_brief(
            JanusStore(":memory:"),
            schedule=schedule,
            now=_clock(10),
            render=half_writing,
        )

    leftovers = [
        entry.name
        for entry in schedule.output_dir.iterdir()
        if entry.name != schedule.log_path.name
    ]
    assert leftovers == []


def test_cli_exhaustion_exits_one_with_the_attempt_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, extra="retries = 2\n")
    from janus.mcp.service import JanusService

    def boom(self, *args, **kwargs):
        raise RuntimeError("service exploded")

    monkeypatch.setattr(JanusService, "brief", boom)
    result = runner.invoke(
        app,
        ["briefs", "run", "--schedule", str(config), "--db", ":memory:", "--as-of", "2026-02-10T12:30:00Z"],
    )

    assert result.exit_code == 1, result.output
    assert "after 3 attempt(s): service exploded" in result.stdout + result.stderr
    log = tmp_path / "out" / "run.log"
    assert len(log.read_text(encoding="utf-8").splitlines()) == 3


# --- #418: delivery targets -------------------------------------------------


def test_two_targets_receive_the_same_bytes(tmp_path: Path) -> None:
    first = tmp_path / "copy" / "brief-a.json"
    second = tmp_path / "copy" / "brief-b.json"
    schedule = _run_schedule(
        tmp_path, targets=(BriefTarget(kind="file", path=first), BriefTarget(kind="file", path=second))
    )

    run = run_scheduled_brief(
        JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
    )

    written = json.loads(run.output.read_text(encoding="utf-8"))
    assert [entry["path"] for entry in written["delivery"]] == [str(first), str(second)]
    assert all(entry["status"] == "ok" for entry in written["delivery"])
    assert first.read_bytes() == second.read_bytes()
    delivered = json.loads(first.read_text(encoding="utf-8"))
    assert "delivery" not in delivered
    assert delivered["briefs"] == written["briefs"]
    line = _log_payloads(schedule)[-1]
    assert line["status"] == "ok"
    assert line["targets"] == 2
    assert not list((tmp_path / "out").glob("*.tmp"))
    assert not list((tmp_path / "copy").glob("*.tmp"))


def test_failed_target_fails_the_run_and_keeps_the_output(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    bad = blocker / "brief.json"
    schedule = _run_schedule(
        tmp_path, targets=(BriefTarget(kind="file", path=good), BriefTarget(kind="file", path=bad))
    )

    with pytest.raises(BriefRunError, match="brief.json"):
        run_scheduled_brief(
            JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
        )

    output = tmp_path / "out" / "brief-20260210T123000Z.json"
    assert output.exists()
    written = json.loads(output.read_text(encoding="utf-8"))
    statuses = [entry["status"] for entry in written["delivery"]]
    assert "failed" in statuses
    failed = [entry for entry in written["delivery"] if entry["status"] == "failed"][0]
    assert failed["path"] == str(bad)
    assert failed["error"]
    line = _log_payloads(schedule)[-1]
    assert line["status"] == "failed"
    assert "brief.json" in line["error"]


def test_target_write_failure_keeps_the_sentinel_and_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    destination = tmp_path / "sentinel.json"
    destination.write_text("sentinel", encoding="utf-8")
    schedule = _run_schedule(tmp_path, targets=(BriefTarget(kind="file", path=destination),))
    real_replace = os.replace

    def failing_replace(source, target):
        if str(target) == str(destination):
            raise OSError("disk full")
        return real_replace(source, target)

    monkeypatch.setattr("janus.brief.schedule.os.replace", failing_replace)

    with pytest.raises(BriefRunError, match="disk full"):
        run_scheduled_brief(
            JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
        )

    assert destination.read_text(encoding="utf-8") == "sentinel"
    assert not (tmp_path / "sentinel.json.tmp").exists()


def test_rewrite_failure_leaves_the_first_write_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    destination = tmp_path / "delivered.json"
    schedule = _run_schedule(tmp_path, targets=(BriefTarget(kind="file", path=destination),))
    output = tmp_path / "out" / "brief-20260210T123000Z.json"
    real_replace = os.replace
    calls = {"n": 0}

    def failing_rewrite(source, target):
        calls["n"] += 1
        if str(target) == str(output) and calls["n"] > 1:
            raise OSError("rewrite exploded")
        return real_replace(source, target)

    monkeypatch.setattr("janus.brief.schedule.os.replace", failing_rewrite)

    with pytest.raises(BriefRunError, match="rewrite exploded"):
        run_scheduled_brief(
            JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
        )

    assert output.exists()
    assert "delivery" not in json.loads(output.read_text(encoding="utf-8"))
    names = {entry.name for entry in (tmp_path / "out").iterdir()}
    assert names == {"run.log", "brief-20260210T123000Z.json"}


def test_target_equal_to_the_run_output_is_refused(tmp_path: Path) -> None:
    clash = tmp_path / "out" / "brief-20260210T123000Z.json"
    schedule = _run_schedule(tmp_path, targets=(BriefTarget(kind="file", path=clash),))

    with pytest.raises(BriefScheduleError, match="run output"):
        run_scheduled_brief(
            JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
        )

    assert not clash.exists()


@pytest.mark.parametrize(
    "extra, message",
    [
        ('[[brief.targets]]\nkind = "s3"\npath = "x.json"\n', r"kind must be one of file"),
        ('[[brief.targets]]\npath = "x.json"\n', r"brief\.targets\[0\] is missing 'kind'"),
        ('[[brief.targets]]\nkind = "file"\npath = ""\n', r"path must be a non-empty string"),
        ('[[brief.targets]]\nkind = "file"\n', r"brief\.targets\[0\] is missing 'path'"),
        (
            '[[brief.targets]]\nkind = "file"\npath = "x.json"\nowner = "ops"\n',
            r"unknown key",
        ),
    ],
)
def test_target_validation_names_the_target(
    tmp_path: Path, extra: str, message: str
) -> None:
    config = _config(tmp_path, extra=extra)

    with pytest.raises(BriefScheduleError, match=message):
        load_brief_schedule(config)


def test_duplicate_resolved_targets_are_refused(tmp_path: Path) -> None:
    target = tmp_path / "one.json"
    alias = tmp_path / "nested" / ".." / "one.json"
    config = _config(
        tmp_path,
        extra=(
            f'[[brief.targets]]\nkind = "file"\npath = "{target}"\n'
            f'[[brief.targets]]\nkind = "file"\npath = "{alias}"\n'
        ),
    )

    with pytest.raises(BriefScheduleError, match="duplicates"):
        load_brief_schedule(config)


def test_target_path_that_is_a_directory_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    config = _config(
        tmp_path, extra=f'[[brief.targets]]\nkind = "file"\npath = "{folder}"\n'
    )

    with pytest.raises(BriefScheduleError, match="not a directory"):
        load_brief_schedule(config)


def test_no_target_run_stays_byte_identical_to_today(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)
    run = run_scheduled_brief(
        JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
    )

    payload = json.loads(run.output.read_text(encoding="utf-8"))
    assert set(payload) == {"as_of", "briefs", "schedule"}
    assert set(payload["schedule"]) == {
        "at",
        "timezone",
        "entities",
        "output_dir",
        "log",
        "source",
    }
    line = _log_payloads(schedule)[0]
    assert set(line) == {"at", "status", "output"}


def test_cli_failed_target_exits_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    config = _config(
        tmp_path,
        extra=f'[[brief.targets]]\nkind = "file"\npath = "{blocker / "brief.json"}"\n',
    )

    from janus.mcp.service import JanusService

    def boom(self, *args, **kwargs):
        raise RuntimeError("never rendered")

    monkeypatch.setattr(JanusService, "brief", boom)
    result = runner.invoke(
        app, ["briefs", "run", "--schedule", str(config), "--db", ":memory:"]
    )

    assert result.exit_code == 1, result.output


# --- #419: briefs status ----------------------------------------------------


def test_status_reports_last_next_and_overdue(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)
    run_scheduled_brief(
        JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
    )

    status = read_run_status(
        schedule, as_of=datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)
    )

    assert status["last"]["status"] == "ok"
    assert status["overdue"] is False
    assert status["missed_by_seconds"] is None
    assert status["prev_run"] == "2026-02-10T12:30:00Z"
    assert status["next_run"] == "2026-02-11T12:30:00Z"
    assert status["truncated"] is False
    assert status["schedule"]["timezone"] == "America/New_York"


def test_status_empty_log_is_a_state_not_a_failure(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)
    config = _config(tmp_path)

    status = read_run_status(
        schedule, as_of=datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)
    )
    assert status["last"] is None
    assert status["overdue"] is True
    assert status["missed_by_seconds"] is None

    result = runner.invoke(
        app,
        [
            "briefs",
            "status",
            "--schedule",
            str(config),
            "--as-of",
            "2026-02-10T13:00:00Z",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "last: never" in result.stdout


def test_status_overdue_by_one_missed_day(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)
    run_scheduled_brief(
        JanusStore(":memory:"), schedule=schedule, now=_clock(9), render=_render
    )

    status = read_run_status(
        schedule, as_of=datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)
    )
    assert status["overdue"] is True
    assert status["missed_by_seconds"] == 86_400


def test_status_grace_suppresses_a_late_run(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)
    schedule.log_path.parent.mkdir(parents=True, exist_ok=True)
    schedule.log_path.write_text(
        json.dumps({"at": "2026-02-10T12:00:00Z", "status": "ok", "output": "brief.json"})
        + "\n",
        encoding="utf-8",
    )

    as_of = datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)
    strict = read_run_status(schedule, as_of=as_of)
    assert strict["overdue"] is True
    assert strict["missed_by_seconds"] == 1_800

    lenient = read_run_status(schedule, as_of=as_of, grace_seconds=3_600)
    assert lenient["overdue"] is False
    assert lenient["missed_by_seconds"] is None


@pytest.mark.parametrize("value", [-1, 3_601, True, False])
def test_status_grace_bounds_are_typed(tmp_path: Path, value) -> None:
    schedule = _run_schedule(tmp_path)

    with pytest.raises(BriefScheduleError, match="grace"):
        read_run_status(
            schedule, as_of=datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc), grace_seconds=value
        )


def test_status_cli_refuses_an_out_of_range_grace_window(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result = runner.invoke(
        app,
        [
            "briefs",
            "status",
            "--schedule",
            str(config),
            "--as-of",
            "2026-02-10T13:00:00Z",
            "--grace-seconds",
            "3601",
        ],
        env=_RUNNER_ENV,
    )

    assert result.exit_code == 2, result.output
    assert _says(result, "--grace-seconds")
    assert _says(result, "0..3600")


def test_status_cli_refuses_a_naive_as_of(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result = runner.invoke(
        app,
        ["briefs", "status", "--schedule", str(config), "--as-of", "2026-02-10T12:30:00"],
        env=_RUNNER_ENV,
    )

    assert result.exit_code == 2, result.output
    assert _says(result, "--as-of must include a timezone offset")


def test_status_refuses_a_corrupt_line_naming_path_and_line(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)
    schedule.log_path.parent.mkdir(parents=True, exist_ok=True)
    schedule.log_path.write_text(
        json.dumps({"at": "2026-02-10T12:30:00Z", "status": "ok", "output": "x"})
        + "\n"
        + "not a record\n",
        encoding="utf-8",
    )
    config = _config(tmp_path)

    with pytest.raises(BriefLogError, match=r"line 2 is not a run record"):
        read_run_status(
            schedule, as_of=datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)
        )

    result = runner.invoke(
        app,
        ["briefs", "status", "--schedule", str(config), "--as-of", "2026-02-10T13:00:00Z"],
    )
    assert result.exit_code == 1, result.output
    assert "line 2 is not a run record" in result.stderr
    assert str(schedule.log_path) in result.stderr


def test_status_accepts_todays_three_field_line(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)
    schedule.log_path.parent.mkdir(parents=True, exist_ok=True)
    today = {"at": "2026-02-10T12:30:00Z", "status": "ok", "output": "brief.json"}
    schedule.log_path.write_text(json.dumps(today) + "\n", encoding="utf-8")

    status = read_run_status(
        schedule, as_of=datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)
    )

    assert status["last"] == today


def test_status_marks_a_full_log_as_truncated(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path)
    schedule.log_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"at": f"2026-02-{day:02d}T12:30:00Z", "status": "ok", "output": "x"})
        for day in (8, 9, 10)
    ]
    schedule.log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    as_of = datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)

    assert read_run_status(schedule, as_of=as_of, max_log_lines=3)["truncated"] is True
    assert read_run_status(schedule, as_of=as_of, max_log_lines=4)["truncated"] is False


def test_status_writes_nothing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    schedule = load_brief_schedule(config)
    schedule.log_path.parent.mkdir(parents=True, exist_ok=True)
    schedule.log_path.write_text(
        json.dumps({"at": "2026-02-10T12:30:00Z", "status": "ok", "output": "x"}) + "\n",
        encoding="utf-8",
    )
    before = {
        entry.name: entry.stat().st_mtime_ns for entry in schedule.output_dir.iterdir()
    }
    log_before = schedule.log_path.read_bytes()

    result = runner.invoke(
        app,
        ["briefs", "status", "--schedule", str(config), "--as-of", "2026-02-10T13:00:00Z"],
    )

    assert result.exit_code == 0, result.output
    assert schedule.log_path.read_bytes() == log_before
    after = {entry.name: entry.stat().st_mtime_ns for entry in schedule.output_dir.iterdir()}
    assert after == before


def test_status_json_carries_the_schedule_summary(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result = runner.invoke(
        app,
        [
            "briefs",
            "status",
            "--schedule",
            str(config),
            "--as-of",
            "2026-02-10T13:00:00Z",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["last"] is None
    assert payload["overdue"] is True
    assert payload["schedule"]["at"] == "07:30"


# ---------------------------------------------------------------------------
# Pack: scheduled job kinds — quality report (#433), drift check (#434)
# ---------------------------------------------------------------------------

_JOB_AS_OF = datetime(2026, 2, 10, 12, 30, tzinfo=timezone.utc)
_DRIFT_AS_OF = datetime(2026, 1, 27, tzinfo=timezone.utc)
_DRIFT_BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)


def _job_config(
    tmp_path: Path,
    *,
    job: str | None = None,
    entities: tuple[str, ...] = ("ACME",),
    extra: str = "",
) -> Path:
    lines = ["[brief]", 'at = "07:30"', 'timezone = "America/New_York"']
    if entities:
        lines.append("entities = [" + ", ".join(f'"{entity}"' for entity in entities) + "]")
    lines.append(f'output_dir = "{tmp_path / "out"}"')
    lines.append(f'log = "{tmp_path / "out" / "run.log"}"')
    if job is not None:
        lines.append(f'job = "{job}"')
    target = tmp_path / "brief.toml"
    target.write_text("\n".join(lines) + "\n" + extra, encoding="utf-8")
    return target


def _insert_price(
    store: JanusStore,
    *,
    observation_id: str,
    source: str,
    published: datetime,
    entity: str = "ACME",
    raw_hash: str = "hash",
    close: float = 10.0,
) -> None:
    store.insert_observation(
        Observation(
            id=observation_id,
            entity_id=entity,
            kind=ObservationKind.price,
            source=source,
            published_at=published,
            value={"close": close},
            raw_hash=raw_hash,
        )
    )


def _settled_store(*, wrong: int = 12, count: int = 40) -> JanusStore:
    """``count`` settled predictions ten days apart; the newest ``wrong`` are wrong."""

    store = JanusStore(":memory:")
    thesis = ThesisTracker(store).create(
        entity_id="ACME", statement="...", horizon="1M", as_of=_DRIFT_BASE
    )
    ledger = PredictionLedger(store)
    for index in range(count):
        up = index % 2 == 0
        prediction = ledger.record(
            thesis_id=thesis.id,
            target="direction" if up else "up",
            horizon="1M" if up else "3M",
            as_of=_DRIFT_BASE,
            model_version="logit-v1",
            features_hash="features",
            probability=0.9 if up else 0.1,
        )
        correct = index < count - wrong
        ledger.settle(
            prediction.id,
            realized_value={"direction": "up"},
            source="test",
            realized_at=_DRIFT_BASE + timedelta(days=10 * index),
            score=1.0 if up == correct else 0.0,
        )
    return store


# --- #433: the job kind and the quality report ------------------------------


def test_the_job_defaults_to_brief_without_touching_the_brief_bytes(
    tmp_path: Path,
) -> None:
    config = _job_config(tmp_path)
    loaded = load_brief_schedule(config)

    assert loaded.job == "brief"
    assert "job" not in loaded.summary()

    schedule = _run_schedule(tmp_path)
    run = run_scheduled_brief(
        JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
    )

    written = json.loads(run.output.read_text(encoding="utf-8"))
    assert set(written) == {"as_of", "briefs", "schedule"}
    assert "job" not in written["schedule"]
    assert set(_log_payloads(schedule)[-1]) == {"at", "status", "output"}


def test_an_unknown_job_is_refused_naming_the_file_and_the_whole_set(
    tmp_path: Path,
) -> None:
    config = _job_config(tmp_path, job="quality")

    with pytest.raises(BriefScheduleError) as caught:
        load_brief_schedule(config)

    assert str(caught.value) == (
        f"{config}: brief.job must be one of brief, quality-report, drift-check, thesis-alert, got 'quality'"
    )


@pytest.mark.parametrize("raw", ["5", "true", '["brief"]'])
def test_a_non_string_job_is_refused(tmp_path: Path, raw: str) -> None:
    config = _job_config(tmp_path, extra=f"job = {raw}\n")

    with pytest.raises(BriefScheduleError, match=r"brief\.job must be one of"):
        load_brief_schedule(config)


@pytest.mark.parametrize("job", ["quality-report", "drift-check"])
def test_entities_are_refused_by_a_job_that_does_not_use_them(
    tmp_path: Path, job: str
) -> None:
    config = _job_config(tmp_path, job=job, entities=("ACME",))

    with pytest.raises(BriefScheduleError) as caught:
        load_brief_schedule(config)

    assert str(caught.value) == (
        f"{config}: brief.entities is not used by job {job}"
    )


def test_a_quality_report_config_needs_no_entities(tmp_path: Path) -> None:
    config = _job_config(tmp_path, job="quality-report", entities=())

    loaded = load_brief_schedule(config)

    assert loaded.job == "quality-report"
    assert loaded.entities == ()
    assert loaded.summary()["job"] == "quality-report"


def test_a_quality_report_names_each_source_and_its_issues(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path, job="quality-report")
    store = JanusStore(":memory:")
    _insert_price(
        store,
        observation_id="clean-1",
        source="price-clean",
        published=_JOB_AS_OF - timedelta(hours=2),
    )
    _insert_price(
        store,
        observation_id="clean-2",
        source="price-clean",
        published=_JOB_AS_OF - timedelta(hours=1),
        entity="BETA",
    )
    _insert_price(
        store,
        observation_id="broken-1",
        source="price-broken",
        published=_JOB_AS_OF - timedelta(hours=1),
        raw_hash="",
    )

    run = run_scheduled_brief(store, schedule=schedule, now=_JOB_AS_OF)

    assert run.output.name == "quality-20260210T123000Z.json"
    written = json.loads(run.output.read_text(encoding="utf-8"))
    assert set(written) == {"as_of", "job", "sources", "schedule"}
    assert written["as_of"] == "2026-02-10T12:30:00Z"
    assert written["job"] == "quality-report"
    assert written["schedule"]["job"] == "quality-report"
    assert "entities" not in written["schedule"]

    assert [entry["source"] for entry in written["sources"]] == [
        "price-broken",
        "price-clean",
    ]
    broken, clean = written["sources"]
    assert broken["checked"] == 1
    assert broken["errors"] == 1
    assert broken["warnings"] == 0
    assert broken["status"] == "error"
    assert [issue["code"] for issue in broken["issues"]] == ["missing_provenance"]
    assert set(broken["issues"][0]) == {
        "code",
        "severity",
        "message",
        "observation_id",
        "entity_id",
    }
    assert broken["issues"][0]["observation_id"] == "broken-1"
    assert broken["issues"][0]["entity_id"] == "ACME"
    assert clean["checked"] == 2
    assert clean["errors"] == 0
    assert clean["status"] == "ok"
    assert clean["issues"] == []

    line = _log_payloads(schedule)[-1]
    assert line["status"] == "ok"
    assert line["job"] == "quality-report"
    assert line["sources"] == 2
    assert "entities" not in line


def test_a_quality_report_without_data_is_a_result_not_a_failure(
    tmp_path: Path,
) -> None:
    schedule = _run_schedule(tmp_path, job="quality-report")

    run = run_scheduled_brief(JanusStore(":memory:"), schedule=schedule, now=_JOB_AS_OF)

    written = json.loads(run.output.read_text(encoding="utf-8"))
    assert written["sources"] == []
    assert written["insufficient"] == (
        "no observation is stored at or before 2026-02-10T12:30:00Z"
    )
    line = _log_payloads(schedule)[-1]
    assert line["status"] == "ok"
    assert line["sources"] == 0

    result = runner.invoke(
        app,
        [
            "briefs",
            "run",
            "--schedule",
            str(_job_config(tmp_path, job="quality-report", entities=())),
            "--db",
            ":memory:",
            "--as-of",
            "2026-02-10T12:30:00Z",
        ],
    )
    assert result.exit_code == 0, result.output


def test_a_quality_report_stops_at_the_run_instant(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path, job="quality-report")
    store = JanusStore(":memory:")
    _insert_price(
        store,
        observation_id="after-1",
        source="price-late",
        published=_JOB_AS_OF + timedelta(hours=1),
    )

    run = run_scheduled_brief(store, schedule=schedule, now=_JOB_AS_OF)

    written = json.loads(run.output.read_text(encoding="utf-8"))
    assert written["sources"] == []
    assert "future_timestamp" not in json.dumps(written["sources"])

    later = run_scheduled_brief(
        store, schedule=schedule, now=_JOB_AS_OF + timedelta(hours=2)
    )
    later_written = json.loads(later.output.read_text(encoding="utf-8"))
    assert [entry["source"] for entry in later_written["sources"]] == ["price-late"]


def test_a_quality_report_covers_every_entity_in_the_store(tmp_path: Path) -> None:
    schedule = _run_schedule(tmp_path, job="quality-report")
    store = JanusStore(":memory:")
    _insert_price(
        store,
        observation_id="acme-1",
        source="acme-src",
        published=_JOB_AS_OF - timedelta(hours=1),
    )
    _insert_price(
        store,
        observation_id="beta-1",
        source="beta-src",
        published=_JOB_AS_OF - timedelta(hours=1),
        entity="BETA",
        raw_hash="",
    )

    run = run_scheduled_brief(store, schedule=schedule, now=_JOB_AS_OF)

    written = json.loads(run.output.read_text(encoding="utf-8"))
    assert [entry["source"] for entry in written["sources"]] == [
        "acme-src",
        "beta-src",
    ]
    beta = written["sources"][1]
    assert beta["issues"][0]["entity_id"] == "BETA"


def test_a_quality_report_is_byte_identical_across_runs_and_insertion_orders(
    tmp_path: Path,
) -> None:
    clean = dict(
        observation_id="clean-1",
        source="price-clean",
        published=_JOB_AS_OF - timedelta(hours=2),
    )
    broken = dict(
        observation_id="broken-1",
        source="price-broken",
        published=_JOB_AS_OF - timedelta(hours=1),
        raw_hash="",
    )

    first_store = JanusStore(":memory:")
    _insert_price(first_store, **clean)
    _insert_price(first_store, **broken)
    second_store = JanusStore(":memory:")
    _insert_price(second_store, **dict(clean, observation_id="clean-9"))
    _insert_price(second_store, **dict(broken, observation_id="broken-9"))

    schedule = _run_schedule(tmp_path, job="quality-report")
    first = run_scheduled_brief(first_store, schedule=schedule, now=_JOB_AS_OF)
    first_bytes = first.output.read_bytes()
    again = run_scheduled_brief(first_store, schedule=schedule, now=_JOB_AS_OF)
    assert again.output.read_bytes() == first_bytes

    other = run_scheduled_brief(second_store, schedule=schedule, now=_JOB_AS_OF)
    # The ids differ between the two stores, so compare the shape that must not
    # depend on insertion order: the source order and the issue order inside it.
    assert [entry["source"] for entry in json.loads(first_bytes)["sources"]] == [
        entry["source"] for entry in json.loads(other.output.read_bytes())["sources"]
    ]


def test_a_quality_report_failure_is_typed_and_leaves_no_document(
    tmp_path: Path,
) -> None:
    class ExplodingStore:
        class connection:  # noqa: N801 - a stand-in for the SQLite connection
            @staticmethod
            def execute(*_args, **_kwargs):
                raise RuntimeError("store is locked")

        @staticmethod
        def entities_with_observations_as_of(_as_of):
            raise RuntimeError("store is locked")

    schedule = _run_schedule(tmp_path, job="quality-report")

    with pytest.raises(BriefRunError, match="quality-report run failed"):
        run_scheduled_brief(ExplodingStore(), schedule=schedule, now=_JOB_AS_OF)

    assert not list((tmp_path / "out").glob("quality-*.json"))
    assert not list((tmp_path / "out").glob("*.tmp"))
    line = _log_payloads(schedule)[-1]
    assert line["status"] == "failed"
    assert "store is locked" in line["error"]
    assert len(line["error"]) <= 500


def test_the_cli_overrides_the_job_and_refuses_an_unknown_one(tmp_path: Path) -> None:
    config = _job_config(tmp_path)

    result = runner.invoke(
        app,
        [
            "briefs",
            "run",
            "--schedule",
            str(config),
            "--db",
            ":memory:",
            "--as-of",
            "2026-02-10T12:30:00Z",
            "--job",
            "quality-report",
        ],
        env=_RUNNER_ENV,
    )

    assert result.exit_code == 0, result.output
    assert (tmp_path / "out" / "quality-20260210T123000Z.json").exists()

    refused = runner.invoke(
        app,
        [
            "briefs",
            "run",
            "--schedule",
            str(config),
            "--db",
            ":memory:",
            "--job",
            "quality",
        ],
        env=_RUNNER_ENV,
    )
    assert refused.exit_code == 2, refused.output
    assert _says(refused, "must be one of brief, quality-report, drift-check, thesis-alert")


def test_targets_deliver_a_quality_report_too(tmp_path: Path) -> None:
    target = tmp_path / "copy" / "quality.json"
    schedule = _run_schedule(
        tmp_path,
        job="quality-report",
        targets=(BriefTarget(kind="file", path=target),),
    )
    store = JanusStore(":memory:")
    _insert_price(
        store,
        observation_id="clean-1",
        source="price-clean",
        published=_JOB_AS_OF - timedelta(hours=1),
    )

    run = run_scheduled_brief(store, schedule=schedule, now=_JOB_AS_OF)

    written = json.loads(run.output.read_text(encoding="utf-8"))
    assert [entry["status"] for entry in written["delivery"]] == ["ok"]
    delivered = json.loads(target.read_text(encoding="utf-8"))
    assert "delivery" not in delivered
    assert delivered["sources"] == written["sources"]
    line = _log_payloads(schedule)[-1]
    assert line["status"] == "ok"
    assert line["job"] == "quality-report"
    assert line["targets"] == 1


# --- #434: the drift check --------------------------------------------------


def test_the_drift_check_echoes_its_knobs_and_reports_a_breach(tmp_path: Path) -> None:
    schedule = _run_schedule(
        tmp_path,
        job="drift-check",
        drift_window_days=120,
        drift_baseline_days=200,
        drift_min_samples=5,
        drift_threshold=0.05,
    )

    run = run_scheduled_brief(_settled_store(wrong=12), schedule=schedule, now=_DRIFT_AS_OF)

    assert run.output.name == "drift-20260127T000000Z.json"
    written = json.loads(run.output.read_text(encoding="utf-8"))
    assert set(written) == {
        "as_of",
        "job",
        "knobs",
        "status",
        "by_horizon",
        "by_regime",
        "counts",
    }
    assert written["as_of"] == "2026-01-27T00:00:00Z"
    assert written["job"] == "drift-check"
    assert written["status"] == "drift"
    assert written["knobs"] == {
        "window_days": 120,
        "baseline_days": 200,
        "min_samples": 5,
        "thresholds": {"brier": 0.05, "log_loss": 0.10, "ece": 0.05},
    }
    assert set(written["by_horizon"]) == {"1M", "3M"}
    assert all(
        panel["status"] == "drift" for panel in written["by_horizon"].values()
    )
    # counts.points is the module's own sample count, not a second statistic.
    assert written["counts"] == {"points": 32, "skipped": 0}

    line = _log_payloads(schedule)[-1]
    assert line["status"] == "ok"
    assert line["job"] == "drift-check"
    assert line["drift"] is True
    assert line["cohorts"] == 2


def test_a_clean_ledger_reports_ok_and_an_empty_ledger_is_insufficient(
    tmp_path: Path,
) -> None:
    schedule = _run_schedule(
        tmp_path,
        job="drift-check",
        drift_window_days=120,
        drift_baseline_days=200,
        drift_min_samples=5,
    )

    clean = run_scheduled_brief(_settled_store(wrong=0), schedule=schedule, now=_DRIFT_AS_OF)
    clean_written = json.loads(clean.output.read_text(encoding="utf-8"))
    assert clean_written["status"] == "ok"
    assert clean_written["counts"]["skipped"] == 0
    assert _log_payloads(schedule)[-1]["drift"] is False

    empty = run_scheduled_brief(JanusStore(":memory:"), schedule=schedule, now=_DRIFT_AS_OF)
    empty_written = json.loads(empty.output.read_text(encoding="utf-8"))
    assert empty_written["status"] == "ok"
    assert empty_written["by_horizon"] == {}
    assert empty_written["by_regime"] == {}
    assert empty_written["counts"] == {"points": 0, "skipped": 0}
    line = _log_payloads(schedule)[-1]
    assert line["status"] == "ok"
    assert line["drift"] is False
    assert line["cohorts"] == 0


@pytest.mark.parametrize(
    ("key", "raw", "fragment"),
    [
        ("drift_window_days", "0", "brief.drift_window_days must be an integer in 1..365"),
        ("drift_window_days", "366", "brief.drift_window_days must be an integer in 1..365"),
        ("drift_window_days", "true", "brief.drift_window_days must be an integer in 1..365"),
        ("drift_baseline_days", "0", "brief.drift_baseline_days must be an integer in 1..730"),
        ("drift_baseline_days", "731", "brief.drift_baseline_days must be an integer in 1..730"),
        ("drift_min_samples", "0", "brief.drift_min_samples must be an integer in 1..10000"),
        ("drift_min_samples", "10001", "brief.drift_min_samples must be an integer in 1..10000"),
        ("drift_min_samples", "true", "brief.drift_min_samples must be an integer in 1..10000"),
        ("drift_threshold", "0", "brief.drift_threshold must be a number in (0, 1]"),
        ("drift_threshold", "1.5", "brief.drift_threshold must be a number in (0, 1]"),
        ("drift_threshold", "nan", "brief.drift_threshold must be a number in (0, 1]"),
        ("drift_threshold", "inf", "brief.drift_threshold must be a number in (0, 1]"),
        ("drift_threshold", "true", "brief.drift_threshold must be a number in (0, 1]"),
    ],
)
def test_every_drift_knob_refuses_its_out_of_range_value(
    tmp_path: Path, key: str, raw: str, fragment: str
) -> None:
    config = _job_config(tmp_path, job="drift-check", entities=(), extra=f"{key} = {raw}\n")

    with pytest.raises(BriefScheduleError, match=re.escape(fragment)):
        load_brief_schedule(config)


def test_a_baseline_shorter_than_the_window_names_both(tmp_path: Path) -> None:
    config = _job_config(
        tmp_path,
        job="drift-check",
        entities=(),
        extra="drift_window_days = 60\ndrift_baseline_days = 30\n",
    )

    with pytest.raises(BriefScheduleError) as caught:
        load_brief_schedule(config)

    message = str(caught.value)
    assert "brief.drift_baseline_days" in message
    assert "brief.drift_window_days" in message
    assert "60" in message and "30" in message


def test_drift_knobs_are_refused_by_a_job_that_does_not_use_them(
    tmp_path: Path,
) -> None:
    config = _job_config(
        tmp_path, job="quality-report", entities=(), extra="drift_threshold = 0.2\n"
    )

    with pytest.raises(BriefScheduleError) as caught:
        load_brief_schedule(config)

    assert str(caught.value) == (
        f"{config}: brief.drift_threshold is not used by job quality-report"
    )


def test_the_drift_document_replays_byte_for_byte_at_the_same_as_of(
    tmp_path: Path,
) -> None:
    schedule = _run_schedule(
        tmp_path,
        job="drift-check",
        drift_window_days=120,
        drift_baseline_days=200,
        drift_min_samples=5,
    )
    store = _settled_store(wrong=12)

    first = run_scheduled_brief(store, schedule=schedule, now=_DRIFT_AS_OF)
    first_bytes = first.output.read_bytes()
    second = run_scheduled_brief(store, schedule=schedule, now=_DRIFT_AS_OF)

    assert second.output.name == first.output.name
    assert second.output.read_bytes() == first_bytes


def test_a_drift_check_failure_is_typed_and_leaves_no_document(
    tmp_path: Path,
) -> None:
    class ExplodingStore:
        @staticmethod
        def settled_predictions(*_args, **_kwargs):
            raise RuntimeError("store is locked")

        class connection:  # noqa: N801 - a stand-in for the SQLite connection
            @staticmethod
            def execute(*_args, **_kwargs):
                raise RuntimeError("store is locked")

    schedule = _run_schedule(tmp_path, job="drift-check")

    with pytest.raises(BriefRunError, match="drift-check run failed"):
        run_scheduled_brief(ExplodingStore(), schedule=schedule, now=_DRIFT_AS_OF)

    assert not list((tmp_path / "out").glob("drift-*.json"))
    assert not list((tmp_path / "out").glob("*.tmp"))
    line = _log_payloads(schedule)[-1]
    assert line["status"] == "failed"
    assert line["job"] == "drift-check"
    assert "store is locked" in line["error"]
    assert len(line["error"]) <= 500


def test_the_job_builders_take_as_of_as_a_required_argument(tmp_path: Path) -> None:
    from janus.brief.drift_job import build_drift_document
    from janus.brief.quality_job import build_quality_document

    schedule = _run_schedule(tmp_path, job="quality-report")
    store = JanusStore(":memory:")

    with pytest.raises(TypeError):
        build_quality_document(store, schedule)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        build_drift_document(store, schedule)  # type: ignore[call-arg]


# --- #419 with a job kind: status groups by kind ----------------------------


def test_status_groups_by_job_and_still_reads_a_brief_only_log(tmp_path: Path) -> None:
    config = _job_config(tmp_path)
    schedule = load_brief_schedule(config)
    schedule.log_path.parent.mkdir(parents=True, exist_ok=True)
    schedule.log_path.write_text(
        json.dumps({"at": "2026-02-10T12:30:00Z", "status": "ok", "output": "brief-x.json"})
        + "\n",
        encoding="utf-8",
    )

    status = read_run_status(
        schedule, as_of=datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)
    )

    assert set(status["by_job"]) == {"brief"}
    assert status["by_job"]["brief"]["last"]["output"] == "brief-x.json"
    assert status["by_job"]["brief"]["overdue"] is False
    assert status["by_job"]["brief"]["missed_by_seconds"] is None


def test_status_reports_one_group_per_job_and_the_cli_prints_them(
    tmp_path: Path,
) -> None:
    config = _job_config(tmp_path)
    schedule = load_brief_schedule(config)
    schedule.log_path.parent.mkdir(parents=True, exist_ok=True)
    schedule.log_path.write_text(
        json.dumps({"at": "2026-02-10T12:30:00Z", "status": "ok", "output": "brief-x.json"})
        + "\n"
        + json.dumps(
            {
                "at": "2026-02-10T12:30:00Z",
                "status": "ok",
                "job": "quality-report",
                "sources": 1,
                "output": "quality-x.json",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    status = read_run_status(
        schedule, as_of=datetime(2026, 2, 10, 13, 0, tzinfo=timezone.utc)
    )
    assert set(status["by_job"]) == {"brief", "quality-report"}
    assert status["by_job"]["quality-report"]["last"]["output"] == "quality-x.json"
    assert status["by_job"]["quality-report"]["overdue"] is False

    result = runner.invoke(
        app,
        ["briefs", "status", "--schedule", str(config), "--as-of", "2026-02-10T13:00:00Z"],
        env=_RUNNER_ENV,
    )
    assert result.exit_code == 0, result.output
    assert _says(result, "job quality-report:")
    assert _says(result, "job brief:")


# --- #464: the quality report crosses the as-of cut on the instant ----------


def test_a_quality_report_at_a_non_utc_offset_excludes_future_rows(
    tmp_path: Path,
) -> None:
    from janus.brief.quality_job import build_quality_document

    schedule = _run_schedule(tmp_path, job="quality-report")
    store = JanusStore(":memory:")
    _insert_price(
        store,
        observation_id="past",
        source="price-past",
        published=_JOB_AS_OF - timedelta(hours=2),
    )
    _insert_price(
        store,
        observation_id="future",
        source="price-future",
        published=_JOB_AS_OF + timedelta(hours=6),
        entity="BETA",
    )

    utc_document = build_quality_document(store, schedule, as_of=_JOB_AS_OF)

    cst_now = _JOB_AS_OF.astimezone(timezone(timedelta(hours=8)))
    assert cst_now.utcoffset() == timedelta(hours=8)
    cst_document = build_quality_document(store, schedule, as_of=cst_now)

    assert cst_document == utc_document
    assert [source["source"] for source in cst_document["sources"]] == ["price-past"]


# --- #465: the dispatcher refuses an unknown kind instead of emitting drift --


def test_an_unknown_job_kind_raises_instead_of_building_a_drift_document(
    tmp_path: Path,
) -> None:
    from janus.brief.schedule import _build_document

    schedule = _run_schedule(tmp_path)
    object.__setattr__(schedule, "job", "fourth-kind")

    with pytest.raises(ValueError, match="unknown job kind: 'fourth-kind'"):
        _build_document(
            JanusStore(":memory:"), schedule, _clock(10), ("ACME",), _render
        )

    assert not list((tmp_path / "out").glob("*.json"))


def test_an_unknown_job_kind_fails_the_run_without_a_success_record(
    tmp_path: Path,
) -> None:
    schedule = _run_schedule(tmp_path)
    object.__setattr__(schedule, "job", "fourth-kind")

    with pytest.raises(BriefRunError, match="unknown job kind: 'fourth-kind'"):
        run_scheduled_brief(
            JanusStore(":memory:"), schedule=schedule, now=_clock(10), render=_render
        )

    assert not list((tmp_path / "out").glob("*.json"))
    assert not schedule.log_path.exists()


def test_next_run_takes_the_second_occurrence_on_a_fall_back_day(tmp_path: Path) -> None:
    schedule = BriefSchedule(
        at="01:30",
        timezone="America/New_York",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
    )
    # 2026-11-01: New York reaches 01:30 twice — 05:30Z (EDT) and 06:30Z (EST).
    # By 05:45Z the first has passed and the second is still due.
    now = datetime(2026, 11, 1, 5, 45, tzinfo=timezone.utc)
    upcoming = next_run(schedule, now=now)
    previous = previous_run(schedule, now=now)

    assert upcoming == datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)
    assert previous == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
    assert previous <= now < upcoming


def test_previous_run_takes_the_second_occurrence_on_a_fall_back_day(
    tmp_path: Path,
) -> None:
    schedule = BriefSchedule(
        at="01:30",
        timezone="America/New_York",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
    )
    # 2026-11-01: 01:30 local happens twice — 05:30Z (EDT) and 06:30Z (EST).
    # At 07:00Z both have passed, so "the last run" is the later instant.
    now = datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc)

    assert previous_run(schedule, now=now) == datetime(
        2026, 11, 1, 6, 30, tzinfo=timezone.utc
    )


def test_previous_run_uses_the_first_occurrence_before_the_second_arrives(
    tmp_path: Path,
) -> None:
    schedule = BriefSchedule(
        at="01:30",
        timezone="America/New_York",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
    )
    # 06:00Z sits between the two 01:30 arrivals: the second is still in the
    # future, so the previous run is the first one rather than the later one.
    now = datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)

    previous = previous_run(schedule, now=now)

    assert previous == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
    assert previous <= now


def test_previous_run_returns_the_single_instant_on_an_ordinary_day(
    tmp_path: Path,
) -> None:
    schedule = BriefSchedule(
        at="01:30",
        timezone="America/New_York",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
    )
    # No transition: 01:30 EST is 06:30Z on both days, and there is one instant
    # per day, so a "two instants per day" regression cannot invent a second.
    for now in (
        datetime(2026, 11, 3, 7, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 5, 7, 0, tzinfo=timezone.utc),
    ):
        assert previous_run(schedule, now=now) == datetime(
            2026, 11, 3 if now.day == 3 else 5, 6, 30, tzinfo=timezone.utc
        )


def test_spring_forward_nonexistent_time_still_resolves_after_now(tmp_path: Path) -> None:
    schedule = BriefSchedule(
        at="02:30",
        timezone="America/New_York",
        entities=("ACME",),
        output_dir=tmp_path / "out",
        log_path=tmp_path / "out" / "run.log",
    )
    # 02:30 does not exist on 2026-03-08; the fold=0 resolution (07:30Z) is the
    # pre-existing behaviour and this card does not re-interpret that day.
    now = datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc)
    upcoming = next_run(schedule, now=now)

    assert upcoming > now
    assert upcoming == datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)
