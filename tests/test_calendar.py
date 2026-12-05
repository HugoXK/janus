from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.calendars import CalendarError, CalendarStore, CalendarUnavailable

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "calendars"
ROOT = Path(__file__).resolve().parents[1]
_UNSET = object()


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
    authoritative: object = _UNSET,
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
    if authoritative is not _UNSET:
        payload["authoritative"] = authoritative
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


def _sample_line(*args: str) -> str:
    run = _run(*args)
    assert run.exit_code == 0, run.output
    return run.output


def _session_payload(*args: str) -> dict:
    run = _run(*args, "--json")
    assert run.exit_code == 0, run.output
    return json.loads(run.output)


def test_example_calendars_are_samples_and_the_flag_is_opt_in(tmp_path) -> None:
    """AC1: examples are samples; a declared true is honoured; a missing key is false."""

    store = CalendarStore(EXAMPLES)
    assert len(store.files) == 3
    at = datetime(2026, 2, 1, tzinfo=timezone.utc)
    for calendar in store.files:
        row = store.session(calendar.mic, date(2026, 3, 2), at)
        assert row.authoritative is False, calendar.path
        assert "authoritative" not in calendar.path.read_text(encoding="utf-8")

    _calendar(tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026], authoritative=True)
    _calendar(tmp_path, "XBBB", "2025-11-20T00:00:00Z", years=[2026])
    declared = CalendarStore(tmp_path)
    assert declared.session("XAAA", date(2026, 3, 2), at).authoritative is True
    # The key stays optional: an older file that never heard of it still parses.
    assert declared.session("XBBB", date(2026, 3, 2), at).authoritative is False


def test_sample_rows_say_sample_and_keep_every_existing_json_key() -> None:
    """AC2: the human line says `sample`; --json only gains `authoritative`."""

    line = _sample_line(
        "session", "--mic", "XNAS", "--date", "2026-01-20", "--calendar-dir", str(EXAMPLES)
    )
    assert "sample" in line
    assert (
        "source https://www.nasdaq.com/market-activity/stock-market-holiday-schedule" in line
    )

    payload = _session_payload(
        "session", "--mic", "XNAS", "--date", "2026-01-20", "--calendar-dir", str(EXAMPLES)
    )
    assert payload["authoritative"] is False
    assert payload == {
        "mic": "XNAS",
        "date": "2026-01-20",
        "status": "session",
        "reason": "",
        "open": "09:30",
        "close": "16:00",
        "breaks": [],
        "timezone": "America/New_York",
        "retrieved_at": "2025-11-20",
        "source_uri": "https://www.nasdaq.com/market-activity/stock-market-holiday-schedule",
        "authoritative": False,
    }


def test_authoritative_rows_lose_the_sample_word_but_keep_the_source(tmp_path) -> None:
    """AC3: a declared-authoritative file is not labelled a sample."""

    _calendar(
        tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026], authoritative=True
    )
    line = _sample_line(
        "session", "--mic", "XAAA", "--date", "2026-02-13", "--calendar-dir", str(tmp_path)
    )
    assert "sample" not in line.casefold()
    assert "source https://example.com/XAAA" in line

    payload = _session_payload(
        "session", "--mic", "XAAA", "--date", "2026-02-13", "--calendar-dir", str(tmp_path)
    )
    assert payload["authoritative"] is True
    assert payload["source_uri"] == "https://example.com/XAAA"


@pytest.mark.parametrize("value", ["true", 1, 0, None])
def test_authoritative_must_be_a_json_boolean(tmp_path, value) -> None:
    """AC4: only JSON `true`/`false`; anything else names the field and exits 2."""

    path = _calendar(tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026])
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["authoritative"] = value
    path.write_text(json.dumps(payload), encoding="utf-8")

    run = _run(
        "session", "--mic", "XAAA", "--date", "2026-02-13", "--calendar-dir", str(tmp_path)
    )
    assert run.exit_code == 2, run.output
    assert f"{path}: authoritative must be a boolean" in run.output, run.output
    assert "Traceback" not in run.output, run.output


def test_xhkg_sample_carries_the_lunch_break() -> None:
    """AC5: the sample matches the documented shape and renders both spans."""

    raw = json.loads((EXAMPLES / "XHKG" / "2026-01-15.json").read_text(encoding="utf-8"))
    assert raw["default_session"]["breaks"] == [["12:00", "13:00"]]

    line = _sample_line(
        "session", "--mic", "XHKG", "--date", "2026-03-02",
        "--as-of", "2026-02-01T00:00:00+00:00", "--calendar-dir", str(EXAMPLES),
    )
    assert "session 09:30\u201312:00, 13:00\u201316:00" in line, line

    payload = _session_payload(
        "session", "--mic", "XHKG", "--date", "2026-03-02",
        "--as-of", "2026-02-01T00:00:00+00:00", "--calendar-dir", str(EXAMPLES),
    )
    assert payload["breaks"] == [["12:00", "13:00"]]
    assert (payload["open"], payload["close"]) == ("09:30", "16:00")


def test_a_future_stamp_is_unknown_for_an_earlier_as_of(tmp_path) -> None:
    """AC7: revisions still resolve by knowledge time; a future stamp is not an error."""

    _calendar(tmp_path, "XAAA", "2025-11-20T00:00:00Z", years=[2026], close="16:00")
    _calendar(tmp_path, "XAAA", "2026-01-15T00:00:00Z", years=[2026], close="15:00")
    store = CalendarStore(tmp_path)

    old = store.session("XAAA", date(2026, 3, 2), datetime(2025, 12, 1, tzinfo=timezone.utc))
    new = store.session("XAAA", date(2026, 3, 2), datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert (old.close, new.close) == ("16:00", "15:00")

    future = tmp_path / "future"
    _calendar(future, "XAAA", "2030-01-01T00:00:00Z", years=[2030])
    future_store = CalendarStore(future)

    with pytest.raises(CalendarUnavailable, match="insufficient data") as excinfo:
        future_store.session(
            "XAAA", date(2030, 3, 1), datetime(2029, 12, 1, tzinfo=timezone.utc)
        )
    assert "2030-01-01" in str(excinfo.value), str(excinfo.value)

    # The stamp is the file's claim, not compared with the reader's clock: a
    # 2030 file is readable for an as_of after it even though the wall clock
    # is years earlier. No clock monkeypatch: the explicit as_of is the input.
    readable = future_store.session(
        "XAAA", date(2030, 3, 1), datetime(2030, 6, 1, tzinfo=timezone.utc)
    )
    assert readable.close == "16:00"
    assert readable.authoritative is False


def test_calendars_docs_describe_samples_and_future_stamps() -> None:
    """AC6 and AC8: the docs carry the sample marker and the knowledge-time rule."""

    text = (ROOT / "docs" / "CALENDARS.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert '"authoritative": true' in text
    assert "sample" in text
    assert "not checked against the reader's clock" in flat


def test_ingestion_docs_record_the_retry_after_limits() -> None:
    """AC10: HTTP-date and the 60s cap are written down, not implied."""

    text = (ROOT / "docs" / "INGESTION.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert "Retry-After" in text
    assert "HTTP-date" in flat
    assert "non-ASCII digit" in flat
    assert "deliberately *shorter*" in flat
