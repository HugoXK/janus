from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.calendars import CalendarError, CalendarStore, CalendarUnavailable

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "calendars"


def _run(*args: str):
    return CliRunner().invoke(app, ["calendar", *args])


def _calendar(
    root: Path,
    mic: str,
    retrieved_at: str,
    *,
    years: list[int],
    breaks: list[list[str]] | None = None,
    close: str = "16:00",
    aliases: list[str] | None = None,
    holidays: list[dict] | None = None,
    half_days: list[dict] | None = None,
) -> Path:
    directory = root / mic
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "mic": mic,
        "name": mic,
        "exchange_aliases": aliases if aliases is not None else [mic],
        "timezone": "UTC",
        "retrieved_at": retrieved_at,
        "source_uri": f"https://example.com/{mic}",
        "covered_years": years,
        "default_session": {
            "open": "09:30",
            "close": close,
            "breaks": breaks if breaks is not None else [],
        },
        "holidays": holidays or [],
        "half_days": half_days or [],
    }
    path = directory / f"{retrieved_at[:10]}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_as_of_revision_changes_the_answer() -> None:
    before = _run(
        "session", "--mic", "XHKG", "--date", "2026-12-24",
        "--as-of", "2025-12-01T00:00:00+00:00", "--calendar-dir", str(EXAMPLES),
    )
    assert before.exit_code == 0, before.output
    assert "session 09:30\u201316:00" in before.output
    assert "half-day" not in before.output

    after = _run(
        "session", "--mic", "XHKG", "--date", "2026-12-24",
        "--as-of", "2026-02-01T00:00:00+00:00", "--calendar-dir", str(EXAMPLES),
    )
    assert after.exit_code == 0, after.output
    assert "session 09:30\u201312:00 half-day" in after.output


def test_as_of_before_every_version_is_insufficient_data() -> None:
    run = _run(
        "session", "--mic", "XHKG", "--date", "2026-12-24",
        "--as-of", "2025-06-01T00:00:00+00:00", "--calendar-dir", str(EXAMPLES),
    )
    assert run.exit_code == 3, run.output
    assert "unknown" in run.output
    assert "earliest 2025-11-20" in run.output
    # It never falls back to the newest file.
    assert "half-day" not in run.output


def test_unknown_mic_and_ambiguous_alias_are_usage_errors(tmp_path) -> None:
    unknown = _run(
        "session", "--mic", "NOPE", "--date", "2026-02-17", "--calendar-dir", str(EXAMPLES)
    )
    assert unknown.exit_code == 2
    assert "known MICs: XHKG, XNAS" in unknown.output

    _calendar(tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026], aliases=["SHARED"])
    _calendar(tmp_path, "XBBB", "2025-11-20T00:00:00Z", years=[2026], aliases=["SHARED"])
    ambiguous = _run(
        "session", "--exchange", "shared", "--date", "2026-02-17",
        "--calendar-dir", str(tmp_path),
    )
    assert ambiguous.exit_code == 2
    assert "XAAA" in ambiguous.output and "XBBB" in ambiguous.output
    assert "claimed by more than one venue" in ambiguous.output


def test_exchange_alias_resolves_case_insensitively() -> None:
    run = _run(
        "session", "--exchange", "hkex", "--date", "2026-02-17",
        "--calendar-dir", str(EXAMPLES),
    )
    assert run.exit_code == 0, run.output
    assert run.output.startswith("XHKG 2026-02-17 closed \u2014 Lunar New Year Day 1")


def test_range_prints_every_date_with_no_gaps() -> None:
    run = _run(
        "sessions", "--mic", "XHKG", "--from", "2026-02-13", "--to", "2026-02-24",
        "--calendar-dir", str(EXAMPLES),
    )
    assert run.exit_code == 0, run.output
    lines = run.output.strip().splitlines()
    assert len(lines) == 12
    assert [line.split()[1] for line in lines] == [
        f"2026-02-{day}" for day in range(13, 25)
    ]
    assert "2026-02-14 closed \u2014 weekend" in run.output
    assert "2026-02-15 closed \u2014 weekend" in run.output
    assert "2026-02-16 session 09:30\u201312:00 half-day" in run.output
    for day in (17, 18, 19):
        assert f"2026-02-{day} closed \u2014 Lunar New Year" in run.output

    as_json = _run(
        "sessions", "--mic", "XHKG", "--from", "2026-02-13", "--to", "2026-02-24",
        "--calendar-dir", str(EXAMPLES), "--json",
    )
    rows = json.loads(as_json.output)
    assert len(rows) == 12
    assert [row["date"] for row in rows] == [f"2026-02-{day}" for day in range(13, 25)]
    assert [row["status"] for row in rows if row["date"] in ("2026-02-14", "2026-02-17")] == [
        "closed", "closed",
    ]


def test_out_of_range_year_is_unknown_not_closed() -> None:
    run = _run(
        "session", "--mic", "XHKG", "--date", "2027-01-04", "--calendar-dir", str(EXAMPLES)
    )
    assert run.exit_code == 3, run.output
    assert "2027-01-04 unknown" in run.output
    assert "covers 2026, asked 2027" in run.output


def test_unknown_sessions_carry_the_calendar_provenance(tmp_path) -> None:
    _calendar(tmp_path, "XAAA", "2026-01-01T00:00:00Z", years=[2026])
    store = CalendarStore(tmp_path)

    out_of_range = store.sessions("XAAA", date(2027, 1, 4), date(2027, 1, 5))
    assert [row.status for row in out_of_range] == ["unknown", "unknown"]
    for row in out_of_range:
        assert row.timezone == "UTC"
        assert row.retrieved_at == "2026-01-01"
        assert row.source_uri == "https://example.com/XAAA"

    no_version = store.sessions(
        "XAAA",
        date(2026, 12, 1),
        date(2026, 12, 1),
        datetime(2025, 6, 1, tzinfo=timezone.utc),
    )
    assert no_version[0].status == "unknown"
    assert no_version[0].timezone == "UTC"
    assert no_version[0].retrieved_at == "2026-01-01"
    assert no_version[0].source_uri == "https://example.com/XAAA"

    as_json = _run(
        "session", "--mic", "XAAA", "--date", "2027-01-04",
        "--calendar-dir", str(tmp_path), "--json",
    )
    assert as_json.exit_code == 3, as_json.output
    row = json.loads(as_json.output)
    assert row["status"] == "unknown"
    assert row["timezone"] == "UTC"
    assert row["retrieved_at"] == "2026-01-01"


def test_session_rendering_uses_breaks_and_empty_break_venues(tmp_path) -> None:
    _calendar(
        tmp_path, "XSHG", "2025-11-20T00:00:00Z", years=[2026],
        breaks=[["11:30", "13:00"]], close="15:00",
    )
    shanghai = _run(
        "session", "--mic", "XSHG", "--date", "2026-02-13", "--calendar-dir", str(tmp_path)
    )
    assert shanghai.exit_code == 0, shanghai.output
    assert "session 09:30\u201311:30, 13:00\u201315:00" in shanghai.output

    single = _run(
        "session", "--mic", "XNAS", "--date", "2026-02-13", "--calendar-dir", str(EXAMPLES)
    )
    assert single.exit_code == 0, single.output
    assert "session 09:30\u201316:00 America/New_York" in single.output


def test_weekend_is_checked_after_version_selection(tmp_path) -> None:
    _calendar(tmp_path, "XAAA", "2026-01-01T00:00:00Z", years=[2026])
    # 2026-01-03 is a Saturday, but no version exists at this as_of: unknown,
    # never "closed" just because the calendar would have said weekend.
    run = _run(
        "session", "--mic", "XAAA", "--date", "2026-01-03",
        "--as-of", "2025-06-01T00:00:00+00:00", "--calendar-dir", str(tmp_path),
    )
    assert run.exit_code == 3, run.output
    assert "unknown" in run.output
    assert "weekend" not in run.output


def test_malformed_calendar_is_a_usage_error_naming_the_file(tmp_path) -> None:
    path = _calendar(tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026])
    payload = json.loads(path.read_text())
    payload["default_session"]["open"] = "9:30am"
    path.write_text(json.dumps(payload), encoding="utf-8")

    run = _run(
        "session", "--mic", "XAAA", "--date", "2026-02-13", "--calendar-dir", str(tmp_path)
    )
    assert run.exit_code == 2, run.output
    assert str(path) in run.output
    assert "not HH:MM" in run.output


def test_mic_and_exchange_together_are_refused() -> None:
    run = _run(
        "session", "--mic", "XHKG", "--exchange", "HKEX", "--date", "2026-02-17",
        "--calendar-dir", str(EXAMPLES),
    )
    assert run.exit_code == 2
    assert "exactly one of --mic or --exchange" in run.output


def test_store_selects_newest_version_at_or_before_as_of(tmp_path) -> None:
    _calendar(tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026], close="16:00")
    _calendar(tmp_path, "XAAA", "2026-01-15T00:00:00Z", years=[2026], close="15:00",
              half_days=[{"date": "2026-12-24", "close": "12:00", "name": "Eve"}])
    store = CalendarStore(tmp_path)

    first = store.session(
        "XAAA", date(2026, 12, 24), datetime(2025, 12, 1, tzinfo=timezone.utc)
    )
    assert first.close == "16:00" and first.reason == ""
    second = store.session(
        "XAAA", date(2026, 12, 24), datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    assert second.close == "12:00" and second.half_day

    with pytest.raises(CalendarUnavailable, match="earliest 2025-11-20"):
        store.session("XAAA", date(2026, 12, 24), datetime(2025, 1, 1, tzinfo=timezone.utc))
    with pytest.raises(CalendarError, match="range exceeds"):
        store.sessions(
            "XAAA", date(2026, 1, 1), date(2028, 1, 3), datetime(2026, 2, 1, tzinfo=timezone.utc)
        )


def test_example_files_are_loadable() -> None:
    store = CalendarStore(EXAMPLES)
    assert store.mics() == ["XHKG", "XNAS"]
    assert "hkex" in store.aliases()
    assert store.resolve_mic("HKEX") == "XHKG"


@pytest.mark.parametrize(
    ("breaks", "message"),
    [
        ([["12:00"]], "is not an [open, close] pair"),
        ([["12:00", "13:00", "14:00"]], "is not an [open, close] pair"),
        (["11:30", "13:00"], "is not an [open, close] pair"),
        ([["13:00", "12:00"]], "must open before it closes"),
        ([["12:00", "12:00"]], "must open before it closes"),
        ([["08:00", "09:00"]], "falls outside the session"),
        ([["15:30", "16:30"]], "falls outside the session"),
    ],
)
def test_malformed_break_pairs_are_named_calendar_errors(tmp_path, breaks, message) -> None:
    path = _calendar(tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026], breaks=breaks)

    with pytest.raises(CalendarError) as excinfo:
        CalendarStore(tmp_path)

    text = str(excinfo.value)
    assert str(path) in text, text
    assert "default_session.breaks" in text, text
    assert message in text, text
    assert "invalid calendar (" not in text, text


def test_malformed_break_pair_is_a_usage_error_not_a_traceback(tmp_path) -> None:
    _calendar(tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026], breaks=[["12:00"]])

    run = _run(
        "session", "--mic", "XAAA", "--date", "2026-02-13", "--calendar-dir", str(tmp_path)
    )
    assert run.exit_code == 2, run.output
    assert "error [calendar]" in run.output, run.output
    assert "default_session.breaks" in run.output, run.output
    assert "IndexError" not in run.output, run.output
    assert "invalid calendar (" not in run.output, run.output
