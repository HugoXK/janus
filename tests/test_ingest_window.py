"""Rolling-window ingestion and ``sources poll-run`` (#924).

The CLI layer is pinned here: ``janus ingest --as-of/--lookback-hours`` turns a
cut into ``ingest_window(T, H)`` and keeps the existing scheduler path;
``janus sources poll-run`` runs only the due rows of ``poll_plan(as_of)``, with
adapter preflight, license refusals and a read-only dry run.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.base import DataSource, DataUnavailable
from janus.data.licensing import (
    BUILTIN_POSTURES,
    LicenseDecision,
    LicensePosture,
)
from janus.data.registry import SourceUnavailable
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()

AS_OF = "2026-02-10T00:00:00Z"
CLOCK = datetime(2026, 2, 10, tzinfo=timezone.utc)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Drop ANSI styling (CI sets FORCE_COLOR and Rich splits option names)."""

    return " ".join(_ANSI.sub("", text).split())


class FakeSource(DataSource):
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[tuple[str, datetime, datetime]] = []
        self.closed = False

    def fetch(
        self, entity_id: str, start: datetime, end: datetime
    ) -> list[Observation]:
        self.calls.append((entity_id, start, end))
        return [
            Observation(
                id=f"{self.name}:{entity_id}:{start.isoformat()}",
                entity_id=entity_id,
                kind=ObservationKind.news,
                source=self.name,
                published_at=start,
                value={"title": "ok"},
                raw_hash=f"hash-{self.name}-{entity_id}",
            )
        ]

    def close(self) -> None:
        self.closed = True


def _run_row(
    store: JanusStore,
    identifier: str,
    source: str,
    started_at: str,
    finished_at: str,
    status: str,
    fetched: int = 10,
    failed: int = 0,
) -> None:
    counts = json.dumps(
        {
            "fetched": fetched,
            "failed": failed,
            "stored": fetched - failed,
            "dead_letters": failed,
        }
    )
    store.connection.execute(
        "INSERT INTO ingestion_run "
        "(id, source, started_at, finished_at, status, counts) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (identifier, source, started_at, finished_at, status, counts),
    )
    store.connection.commit()


def _seed_plan(path: Path) -> Path:
    store = JanusStore(path)
    # yfinance and gdelt finished long enough ago to be due at AS_OF; fred
    # finished one minute before the cut, so its next poll is in the future.
    _run_row(
        store,
        "run-yf",
        "yfinance",
        "2026-02-09T21:00:00+00:00",
        "2026-02-09T22:00:00+00:00",
        "completed",
    )
    _run_row(
        store,
        "run-gdelt",
        "gdelt",
        "2026-02-09T19:00:00+00:00",
        "2026-02-09T20:00:00+00:00",
        "completed",
    )
    _run_row(
        store,
        "run-fred",
        "fred",
        "2026-02-09T23:58:00+00:00",
        "2026-02-09T23:59:00+00:00",
        "completed",
    )
    return path


def _patch_build(
    monkeypatch: pytest.MonkeyPatch,
    factories: dict[str, object],
    built: list[str] | None = None,
) -> None:
    import janus.data.registry as registry

    def fake_build(name, settings, **kwargs):
        if built is not None:
            built.append(name)
        value = factories[name]
        if isinstance(value, Exception):
            raise value
        if callable(value):
            return value(name)
        return value

    monkeypatch.setattr(registry, "build_source", fake_build)


def _invoke_ingest(db: Path, *args: str):
    return runner.invoke(
        app,
        [
            "ingest",
            "--source",
            "yfinance",
            "--entities",
            "ACME",
            "--db",
            str(db),
            *args,
        ],
    )


def _invoke_poll_run(db: Path, *args: str):
    return runner.invoke(
        app, ["sources", "poll-run", "--as-of", AS_OF, "--db", str(db), *args]
    )


def _counts(store: JanusStore) -> dict[str, int]:
    return {
        table: int(
            store.connection.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
        )
        for table in (
            "observation",
            "ingestion_run",
            "ingestion_dead_letter",
            "audit_entry",
        )
    }


# --- ingest --as-of / --lookback-hours ---------------------------------------


def test_ingest_as_of_uses_rolling_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FakeSource("yfinance")
    _patch_build(monkeypatch, {"yfinance": source})
    db = tmp_path / "janus.db"

    result = _invoke_ingest(
        db, "--as-of", AS_OF, "--lookback-hours", "12", "--json"
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["start"] == "2026-02-09T12:00:00+00:00"
    assert payload["end"] == "2026-02-10T00:00:00+00:00"
    assert payload["fetched"] == 1 and payload["stored"] == 1
    assert source.calls == [
        (
            "ACME",
            datetime(2026, 2, 9, 12, tzinfo=timezone.utc),
            CLOCK,
        )
    ]


def test_ingest_as_of_defaults_to_72_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_build(monkeypatch, {"yfinance": FakeSource("yfinance")})
    result = _invoke_ingest(tmp_path / "janus.db", "--as-of", AS_OF, "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["start"] == "2026-02-07T00:00:00+00:00"
    assert payload["end"] == "2026-02-10T00:00:00+00:00"


def test_ingest_as_of_reuses_scheduler_dead_letter_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailingSource(FakeSource):
        def fetch(self, entity_id, start, end):
            if entity_id == "BETA":
                raise DataUnavailable("vendor said no")
            return super().fetch(entity_id, start, end)

    source = FailingSource("yfinance")
    _patch_build(monkeypatch, {"yfinance": source})
    db = tmp_path / "janus.db"
    result = runner.invoke(
        app,
        [
            "ingest",
            "--source",
            "yfinance",
            "--entities",
            "ACME,BETA",
            "--as-of",
            AS_OF,
            "--lookback-hours",
            "24",
            "--retries",
            "0",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["failed"] == 1
    assert payload["dead_letters"] == 1
    assert payload["stored"] == 1
    store = JanusStore(db)
    assert store.connection.execute(
        "SELECT COUNT(*) FROM ingestion_dead_letter WHERE entity_id = 'BETA'"
    ).fetchone()[0] == 1


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--start", "2026-01-01", "--end", "2026-01-02", "--as-of", AS_OF], "--as-of"),
        (["--start", "2026-01-01", "--end", "2026-01-02", "--lookback-hours", "24"], "--lookback-hours"),
        (["--as-of", AS_OF, "--lookback-hours", "0"], "--lookback-hours"),
        (["--as-of", AS_OF, "--lookback-hours", "-1"], "--lookback-hours"),
        (["--as-of", AS_OF, "--lookback-hours", "1.5"], "--lookback-hours"),
        (["--start", "2026-01-01"], "--start"),
        (["--end", "2026-01-02"], "--start"),
        (["--as-of", "2026-02-10T00:00:00"], "timezone offset"),
    ],
)
def test_ingest_as_of_argument_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    expected: str,
) -> None:
    _patch_build(monkeypatch, {"yfinance": FakeSource("yfinance")})
    result = _invoke_ingest(tmp_path / "janus.db", *args)
    assert result.exit_code == 2, result.output
    assert expected in _plain(result.output)


# --- sources poll-run --------------------------------------------------------


def test_poll_run_runs_only_due_sources_with_rolling_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    yf = FakeSource("yfinance")
    gd = FakeSource("gdelt")
    built: list[str] = []
    _patch_build(monkeypatch, {"yfinance": yf, "gdelt": gd}, built=built)

    result = _invoke_poll_run(
        db, "--entities", "ACME", "--lookback-hours", "6", "--json"
    )

    assert result.exit_code == 0, result.output
    assert built == ["gdelt", "yfinance"]  # sorted plan; fred is not due
    rows = json.loads(result.stdout)
    assert [row["source"] for row in rows] == ["gdelt", "yfinance"]
    for row in rows:
        assert row["start"] == "2026-02-09T18:00:00+00:00"
        assert row["end"] == "2026-02-10T00:00:00+00:00"
        assert row["status"] == "completed"
        assert row["stored"] == 1
        assert row["failed"] == 0
        assert row["refused"] is False
        assert row["run_id"]
    assert yf.calls == [
        ("ACME", datetime(2026, 2, 9, 18, tzinfo=timezone.utc), CLOCK)
    ]
    assert gd.calls == [
        ("ACME", datetime(2026, 2, 9, 18, tzinfo=timezone.utc), CLOCK)
    ]
    assert yf.closed and gd.closed
    store = JanusStore(db)
    assert store.connection.execute(
        "SELECT COUNT(*) FROM observation"
    ).fetchone()[0] == 2


def test_poll_run_source_filter_repeats_and_no_due_is_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    built: list[str] = []
    _patch_build(
        monkeypatch,
        {"yfinance": FakeSource("yfinance"), "gdelt": FakeSource("gdelt")},
        built=built,
    )
    store = JanusStore(db)
    before = _counts(store)

    not_due = _invoke_poll_run(db, "--source", "fred", "--entities", "ACME", "--json")
    assert not_due.exit_code == 0, not_due.output
    assert json.loads(not_due.stdout) == []
    text = _invoke_poll_run(db, "--source", "fred", "--entities", "ACME")
    assert text.exit_code == 0, text.output
    assert "no sources due" in _plain(text.output)

    filtered = _invoke_poll_run(
        db, "--source", "yfinance", "--source", "yfinance", "--entities", "ACME", "--json"
    )
    assert filtered.exit_code == 0, filtered.output
    assert [row["source"] for row in json.loads(filtered.stdout)] == ["yfinance"]
    assert built == ["yfinance"]
    assert _counts(store)["ingestion_run"] == before["ingestion_run"] + 1
    assert _counts(store)["observation"] == before["observation"] + 1


def test_poll_run_no_due_does_not_write_or_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    built: list[str] = []
    _patch_build(monkeypatch, {}, built=built)
    store = JanusStore(db)
    before = _counts(store)

    result = _invoke_poll_run(
        db, "--source", "fred", "--lookback-hours", "72", "--entities", "ACME", "--json"
    )

    assert result.exit_code == 0, result.output
    assert built == []
    assert json.loads(result.stdout) == []
    assert _counts(store) == before


def test_poll_run_requires_entities_without_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    built: list[str] = []
    _patch_build(monkeypatch, {"yfinance": FakeSource("yfinance")}, built=built)
    store = JanusStore(db)
    before = _counts(store)

    for extra in ((), ("--entities", "")):
        result = _invoke_poll_run(db, *extra)
        assert result.exit_code == 2, result.output
        assert "--entities" in _plain(result.output)
    assert built == []
    assert _counts(store) == before

    preview = _invoke_poll_run(db, "--dry-run", "--json")
    assert preview.exit_code == 0, preview.output
    assert [row["source"] for row in json.loads(preview.stdout)] == [
        "gdelt",
        "yfinance",
    ]
    assert built == []
    assert _counts(store) == before


def test_poll_run_unknown_source_is_exit_two_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    built: list[str] = []
    _patch_build(monkeypatch, {}, built=built)
    store = JanusStore(db)
    before = _counts(store)

    for extra in ((), ("--dry-run",)):
        result = _invoke_poll_run(db, "--source", "mystery", *extra)
        assert result.exit_code == 2, result.output
        assert "mystery" in _plain(result.output)
    assert built == []
    assert _counts(store) == before


def test_poll_run_dry_run_is_read_only_and_skips_adapter_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    built: list[str] = []
    _patch_build(monkeypatch, {}, built=built)
    store = JanusStore(db)
    before = _counts(store)

    result = _invoke_poll_run(
        db, "--lookback-hours", "24", "--entities", "ACME", "--dry-run", "--json"
    )

    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert [row["source"] for row in rows] == ["gdelt", "yfinance"]
    for row in rows:
        assert row["start"] == "2026-02-09T00:00:00+00:00"
        assert row["end"] == "2026-02-10T00:00:00+00:00"
        assert row["due"] is True
        assert row["dry_run"] is True
    assert built == []
    assert _counts(store) == before

    text = _invoke_poll_run(db, "--dry-run", "--source", "gdelt")
    assert text.exit_code == 0, text.output
    plain = _plain(text.output)
    assert "gdelt" in plain
    assert "start=" in plain and "end=" in plain and "due=true" in plain
    assert "dry_run=true" in plain
    assert _counts(store) == before


def test_poll_run_preflight_source_unavailable_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    gdelt = FakeSource("gdelt")
    built: list[str] = []
    # Plan order is gdelt, then yfinance; both are due at AS_OF. gdelt builds
    # first and must be closed, and neither source may write a run row.
    _patch_build(
        monkeypatch,
        {
            "gdelt": gdelt,
            "yfinance": SourceUnavailable("missing TIINGO_API_KEY"),
        },
        built=built,
    )
    store = JanusStore(db)
    before = _counts(store)

    result = _invoke_poll_run(db, "--entities", "ACME")

    assert result.exit_code == 2, result.output
    plain = _plain(result.output)
    assert "yfinance" in plain
    assert "missing TIINGO_API_KEY" in plain
    assert built == ["gdelt", "yfinance"]
    assert gdelt.closed is True
    assert gdelt.calls == []
    assert _counts(store) == before


def test_poll_run_license_refusal_leaves_no_observation_and_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    _patch_build(monkeypatch, {"yfinance": FakeSource("yfinance")})
    denied = LicensePosture(
        source="yfinance",
        storage=LicenseDecision.DENIED,
        export=LicenseDecision.DENIED,
        share=LicenseDecision.DENIED,
    )
    monkeypatch.setitem(BUILTIN_POSTURES, "yfinance", denied)
    store = JanusStore(db)
    before = _counts(store)

    result = _invoke_poll_run(
        db, "--source", "yfinance", "--entities", "ACME", "--json"
    )

    assert result.exit_code == 3, result.output
    rows = json.loads(result.stdout)
    assert len(rows) == 1
    assert rows[0]["source"] == "yfinance"
    assert rows[0]["status"] == "refused"
    assert rows[0]["refused"] is True
    assert rows[0]["refusal_code"] == "license_storage_denied"
    assert rows[0]["stored"] == 0 and rows[0]["fetched"] == 0
    after = _counts(store)
    assert after["observation"] == before["observation"]
    assert after["ingestion_run"] == before["ingestion_run"] + 1
    assert after["audit_entry"] == before["audit_entry"] + 1

    # The same refusal is visible in text form too.
    text = _invoke_poll_run(
        db, "--source", "yfinance", "--entities", "ACME"
    )
    assert text.exit_code == 3, text.output
    plain = _plain(text.output)
    assert "refused=true" in plain
    assert "license_storage_denied" in plain


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--as-of", "2026-02-10T00:00:00"], "timezone offset"),
        (["--as-of", AS_OF, "--lookback-hours", "0"], "--lookback-hours"),
        (["--as-of", AS_OF, "--lookback-hours", "-2"], "--lookback-hours"),
    ],
)
def test_poll_run_argument_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    expected: str,
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    _patch_build(monkeypatch, {})
    result = runner.invoke(
        app, ["sources", "poll-run", "--db", str(db), *args]
    )
    assert result.exit_code == 2, result.output
    assert expected in _plain(result.output)


def test_poll_run_text_output_has_result_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _seed_plan(tmp_path / "janus.db")
    _patch_build(monkeypatch, {"yfinance": FakeSource("yfinance")})
    result = _invoke_poll_run(
        db, "--source", "yfinance", "--entities", "ACME"
    )
    assert result.exit_code == 0, result.output
    plain = _plain(result.output)
    for token in (
        "yfinance",
        "start=2026-02-07T00:00:00+00:00",
        "end=2026-02-10T00:00:00+00:00",
        "run_id=",
        "stored=1",
        "failed=0",
        "refused=false",
    ):
        assert token in plain
