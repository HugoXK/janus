"""#113 — point-in-time macro release calendar and vintage graph."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timezone
from pathlib import Path

from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()

SERIES = "CPIAUCSL"


def _macro(
    obs_id: str,
    *,
    series: str = SERIES,
    period: date,
    published_at: datetime,
    value: float,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id=series,
        kind=ObservationKind.macro,
        source="fred",
        published_at=published_at,
        valid_from=datetime.combine(period, time(0, 0, 0), tzinfo=timezone.utc),
        value={"series_id": series, "date": period.isoformat(), "value": value},
        unit="index",
        raw_hash=f"hash:{obs_id}",
    )


def _vintage(obs_id: str, day: datetime, value: float, *, period: date = date(2026, 1, 1)):
    return _macro(obs_id, period=period, published_at=day, value=value)


def _seed(path: Path) -> Path:
    store = JanusStore(path)
    store.insert_observation(_vintage("v1", datetime(2026, 1, 10, tzinfo=timezone.utc), 1.0))
    store.insert_observation(_vintage("v2", datetime(2026, 2, 10, tzinfo=timezone.utc), 1.2))
    store.insert_observation(_vintage("v3", datetime(2026, 3, 10, tzinfo=timezone.utc), 1.1))
    return path


def _invoke(path: Path, *args: str):
    return runner.invoke(app, ["macro", *args, "--db", str(path)])


def test_macro_vintages_asof_is_the_contract(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(
        path, "vintages", SERIES, "--period", "2026-01-01", "--as-of", "2026-02-15T00:00:00Z"
    )

    assert result.exit_code == 0, result.output
    assert "observation_id=v1" in result.output
    assert "observation_id=v2" in result.output
    assert "observation_id=v3" not in result.output
    assert "value_in_force=1.2" in result.output

    payload = json.loads(
        _invoke(
            path,
            "vintages",
            SERIES,
            "--period",
            "2026-01-01",
            "--as-of",
            "2026-02-15T00:00:00Z",
            "--json",
        ).output
    )
    assert [row["observation_id"] for row in payload["vintages"]] == ["v1", "v2"]
    assert payload["value_in_force"] == 1.2


def test_macro_vintages_revisions_are_exact(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(
        path, "vintages", SERIES, "--period", "2026-01-01", "--as-of", "2026-04-01T00:00:00Z"
    )

    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if line.startswith(SERIES)]
    assert len(lines) == 3
    assert "revision=—" in lines[0]
    assert "revision=+0.2" in lines[1]
    assert "revision=-0.1" in lines[2]

    payload = json.loads(
        _invoke(
            path,
            "vintages",
            SERIES,
            "--period",
            "2026-01-01",
            "--as-of",
            "2026-04-01T00:00:00Z",
            "--json",
        ).output
    )
    assert [row["revision"] for row in payload["vintages"]] == [None, 0.2, -0.1]


def test_macro_vintages_period_filter(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    store = JanusStore(path)
    store.insert_observation(
        _vintage(
            "other",
            datetime(2026, 2, 20, tzinfo=timezone.utc),
            9.9,
            period=date(2026, 2, 1),
        )
    )

    payload = json.loads(
        _invoke(
            path,
            "vintages",
            SERIES,
            "--period",
            "2026-02-01",
            "--as-of",
            "2026-04-01T00:00:00Z",
            "--json",
        ).output
    )
    assert [row["observation_id"] for row in payload["vintages"]] == ["other"]


def test_macro_vintages_before_every_vintage_is_insufficient(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(
        path, "vintages", SERIES, "--period", "2026-01-01", "--as-of", "2026-01-01T00:00:00Z"
    )

    assert result.exit_code == 0, result.output
    assert (
        "insufficient data — no vintages for CPIAUCSL period=2026-01-01 at or before"
        in result.output
    )
    assert "value_in_force" not in result.output


def test_macro_vintages_unknown_series_exits_non_zero(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(
        path, "vintages", "NOSUCHSERIES", "--period", "2026-01-01", "--as-of", "2026-02-15T00:00:00Z"
    )

    assert result.exit_code == 1, result.output
    assert "unknown macro series NOSUCHSERIES" in result.output


def test_macro_calendar_lists_rows_with_provenance(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(
        path, "calendar", "--from", "2026-01-01", "--to", "2026-02-28", "--as-of", "2026-03-01T00:00:00Z"
    )

    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if line.startswith(SERIES)]
    assert len(lines) == 2
    assert "release_date=2026-01-10" in lines[0]
    assert "period=2026-01-01" in lines[0]
    assert "value=1" in lines[0]
    assert "observation_id=v1" in lines[0]
    assert "observation_id=v2" in lines[1]

    payload = json.loads(
        _invoke(
            path,
            "calendar",
            "--from",
            "2026-01-01",
            "--to",
            "2026-02-28",
            "--as-of",
            "2026-03-01T00:00:00Z",
            "--json",
        ).output
    )
    assert [row["observation_id"] for row in payload["rows"]] == ["v1", "v2"]
    assert payload["gaps"] == []


def test_macro_calendar_missing_series_prints_a_line(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(
        path,
        "calendar",
        "--from",
        "2026-02-11",
        "--to",
        "2026-02-11",
        "--series",
        SERIES,
        "--as-of",
        "2026-03-01T00:00:00Z",
    )

    assert result.exit_code == 0, result.output
    assert "insufficient data — no observation for CPIAUCSL on 2026-02-11" in result.output


def test_macro_calendar_empty_range_prints_one_line(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(
        path, "calendar", "--from", "2026-05-01", "--to", "2026-05-31", "--as-of", "2026-06-01T00:00:00Z"
    )

    assert result.exit_code == 0, result.output
    assert "insufficient data — no observations between 2026-05-01 and 2026-05-31" in result.output
    assert result.output.strip().count("\n") == 0


def test_macro_calendar_is_deterministic(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    args = (
        "calendar",
        "--from",
        "2026-01-01",
        "--to",
        "2026-03-31",
        "--as-of",
        "2026-04-01T00:00:00Z",
    )
    first = _invoke(path, *args)
    second = _invoke(path, *args)

    assert first.exit_code == 0 and second.exit_code == 0, first.output
    assert first.output == second.output
    assert json.loads(_invoke(path, *args, "--json").output) == json.loads(
        _invoke(path, *args, "--json").output
    )


def test_macro_rejects_a_backwards_range(tmp_path: Path) -> None:
    path = _seed(tmp_path / "janus.db")
    result = _invoke(
        path, "calendar", "--from", "2026-03-01", "--to", "2026-01-01", "--as-of", "2026-04-01T00:00:00Z"
    )

    assert result.exit_code == 2, result.output
    assert "--from must not be after --to" in result.output


def test_macro_docs_name_both_commands() -> None:
    docs = Path("docs/DATA_MODEL.md").read_text(encoding="utf-8")
    assert "janus macro calendar" in docs
    assert "janus macro vintages" in docs
    assert "value_in_force" in docs


def _plain(output: str) -> str:
    """Drop ANSI escapes and Rich's box glyphs before comparing rendered text.

    Typer renders a usage error through Rich, which boxes and wraps it at the
    console width; a substring assertion on the raw output therefore passes at a
    wide terminal and fails in CI. Removing the box characters and collapsing
    whitespace tests the message, not the terminal.
    """

    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    text = "".join(char for char in text if char not in "│╭╮╰╯─")
    return " ".join(text.split())


def test_macro_vintages_requires_period(tmp_path: Path) -> None:
    """The chain identity is (series, period), so omitting the period is refused."""

    path = _seed(tmp_path / "janus.db")
    result = _invoke(path, "vintages", SERIES, "--as-of", "2026-04-01T00:00:00Z")

    assert result.exit_code == 2, result.output
    assert "--period" in _plain(result.output)


def test_macro_vintages_do_not_mix_reference_periods(tmp_path: Path) -> None:
    """One ALFRED pull, two reference periods: deltas stay inside their period.

    Within-period revisions are `+0.5` and `+0.2`; the cross-period deltas a
    series-only chain used to print are `+1` and `-0.5`.
    """

    path = tmp_path / "janus.db"
    store = JanusStore(path)
    store.insert_observation(_vintage("p1v1", datetime(2026, 2, 10, tzinfo=timezone.utc), 100.0))
    store.insert_observation(
        _vintage("p2v1", datetime(2026, 2, 10, tzinfo=timezone.utc), 101.0, period=date(2026, 2, 1))
    )
    store.insert_observation(_vintage("p1v2", datetime(2026, 3, 10, tzinfo=timezone.utc), 100.5))
    store.insert_observation(
        _vintage("p2v2", datetime(2026, 3, 10, tzinfo=timezone.utc), 101.2, period=date(2026, 2, 1))
    )
    store.close()

    january = json.loads(
        _invoke(
            path,
            "vintages",
            SERIES,
            "--period",
            "2026-01-01",
            "--as-of",
            "2026-04-01T00:00:00Z",
            "--json",
        ).output
    )
    assert [row["observation_id"] for row in january["vintages"]] == ["p1v1", "p1v2"]
    assert [row["revision"] for row in january["vintages"]] == [None, 0.5]
    assert january["value_in_force"] == 100.5
    assert january["period"] == "2026-01-01"

    february = json.loads(
        _invoke(
            path,
            "vintages",
            SERIES,
            "--period",
            "2026-02-01",
            "--as-of",
            "2026-04-01T00:00:00Z",
            "--json",
        ).output
    )
    assert [row["observation_id"] for row in february["vintages"]] == ["p2v1", "p2v2"]
    assert [row["revision"] for row in february["vintages"]] == [None, 0.2]
    assert february["value_in_force"] == 101.2


def test_macro_mode_published_and_observed_are_different_questions(tmp_path: Path) -> None:
    """A backfilled pull has a past `published_at` and an ingest-time `observed_at`."""

    path = tmp_path / "janus.db"
    store = JanusStore(path)
    store.insert_observation(
        Observation(
            id="backfilled",
            entity_id=SERIES,
            kind=ObservationKind.macro,
            source="fred",
            published_at=datetime(2026, 1, 10, tzinfo=timezone.utc),
            observed_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
            valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
            value={"series_id": SERIES, "date": "2026-01-01", "value": 100.0},
            unit="index",
            raw_hash="hash:backfilled",
        )
    )
    store.close()

    common = ("calendar", "--from", "2026-01-01", "--to", "2026-01-31", "--as-of", "2026-02-01T00:00:00Z")
    published = json.loads(_invoke(path, *common, "--json").output)
    assert [row["observation_id"] for row in published["rows"]] == ["backfilled"]
    assert published["mode"] == "published"

    observed = json.loads(_invoke(path, *common, "--mode", "observed", "--json").output)
    assert observed["rows"] == []
    assert observed["mode"] == "observed"
    assert observed["gaps"] == [
        "insufficient data — no observations between 2026-01-01 and 2026-01-31"
    ]

    refused = _invoke(path, *common, "--mode", "nonsense")
    assert refused.exit_code == 2, refused.output
    assert "mode must be 'published' or 'observed'" in refused.output
