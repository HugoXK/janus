"""``janus ingest``: the adapter-to-store half of the console pipeline.

The adapters and the scheduler have their own tests. Here the command layer is
pinned: provider/source validation, the licence gate's exit code, a dead letter
that does not abort the batch, and the JSON summary an operator can log.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.config import Settings
from janus.data.base import DataSource, DataUnavailable
from janus.data.registry import SourceUnavailable, build_source
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Drop ANSI styling and the line wrapping Rich applies to error panels."""

    return " ".join(_ANSI.sub("", text).split())

T0 = datetime(2026, 1, 2, 23, 59, 59, tzinfo=timezone.utc)


class FakeSource(DataSource):
    name = "yfinance"

    def __init__(self, *, name: str = "yfinance", fail: tuple[str, ...] = ()) -> None:
        self.name = name
        self.fail = fail

    def fetch(self, entity_id: str, start: datetime, end: datetime):
        if entity_id in self.fail:
            raise DataUnavailable("vendor said no")
        return [
            Observation(
                id=f"fake:{entity_id}:2026-01-02",
                entity_id=entity_id,
                kind=ObservationKind.price,
                source=self.name,
                published_at=T0,
                value={
                    "date": "2026-01-02",
                    "close": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "volume": 1000.0,
                },
                raw_hash=f"hash-{entity_id}",
            )
        ]


def _invoke(db: Path, *extra: str):
    return runner.invoke(
        app,
        [
            "ingest",
            "--source",
            "yfinance",
            "--entities",
            "ACME,BETA",
            "--start",
            "2026-01-01",
            "--end",
            "2026-01-03",
            "--db",
            str(db),
            *extra,
        ],
    )


class SeriesSource(DataSource):
    """A whole synthetic price history, so two CLI commands can compose."""

    name = "yfinance"

    def fetch(self, entity_id: str, start: datetime, end: datetime):
        observations = []
        day = start.date()
        index = 0
        while day <= end.date():
            if day.weekday() < 5:
                close = round(100.0 + index * 0.1 + 2 * math.sin(index / 7), 6)
                observations.append(
                    Observation(
                        id=f"series:{entity_id}:{day.isoformat()}",
                        entity_id=entity_id,
                        kind=ObservationKind.price,
                        source=self.name,
                        published_at=datetime(
                            day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc
                        ),
                        value={
                            "date": day.isoformat(),
                            "open": close,
                            "high": close + 1,
                            "low": close - 1,
                            "close": close,
                            "volume": 1000.0 + index,
                        },
                        raw_hash=f"series-{entity_id}-{index}",
                    )
                )
            day += timedelta(days=1)
            index += 1
        return observations


def _patch_source(monkeypatch: pytest.MonkeyPatch, source: DataSource) -> None:
    import janus.data.registry as registry

    monkeypatch.setattr(registry, "build_source", lambda *args, **kwargs: source)


def test_registry_names_the_missing_environment_variable(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path, providers={})
    with pytest.raises(SourceUnavailable) as excinfo:
        build_source("tiingo", settings)
    assert "TIINGO_API_KEY" in str(excinfo.value)

    with pytest.raises(SourceUnavailable) as rss:
        build_source("rss", settings)
    assert "--feed" in str(rss.value)

    assert build_source("yfinance", settings).name == "yfinance"


def test_ingest_stores_observations_and_reports_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_source(monkeypatch, FakeSource())
    db = tmp_path / "janus.db"

    result = _invoke(db, "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["source"] == "yfinance"
    assert payload["entities"] == ["ACME", "BETA"]
    assert payload["fetched"] == 2
    assert payload["stored"] == 2
    assert payload["failed"] == 0

    store = JanusStore(str(db))
    assert len(store.query_observations_as_of("ACME", T0)) == 1
    assert len(store.query_observations_as_of("BETA", T0)) == 1


def test_ingest_date_only_bounds_are_the_whole_utc_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_source(monkeypatch, FakeSource())
    result = _invoke(tmp_path / "janus.db", "--json")
    payload = json.loads(result.stdout)
    assert payload["start"] == "2026-01-01T00:00:00+00:00"
    assert payload["end"] == "2026-01-03T23:59:59.999999+00:00"


def test_ingest_rejects_a_naive_timestamp_or_reversed_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_source(monkeypatch, FakeSource())
    db = str(tmp_path / "janus.db")
    naive = runner.invoke(
        app,
        [
            "ingest", "--source", "yfinance", "--entities", "ACME",
            "--start", "2026-01-01T00:00:00", "--end", "2026-01-03", "--db", db,
        ],
    )
    assert naive.exit_code == 2
    assert "timezone offset" in _plain(naive.output)

    reversed_window = runner.invoke(
        app,
        [
            "ingest", "--source", "yfinance", "--entities", "ACME",
            "--start", "2026-01-03", "--end", "2026-01-01", "--db", db,
        ],
    )
    assert reversed_window.exit_code == 2
    assert "--start must not be after --end" in _plain(reversed_window.output)


def test_ingest_refuses_an_unknown_source(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "ingest", "--source", "mystery", "--entities", "ACME",
            "--start", "2026-01-01", "--end", "2026-01-02",
            "--db", str(tmp_path / "janus.db"),
        ],
    )
    assert result.exit_code == 2
    assert "unknown source" in result.output


def test_ingest_licence_refusal_is_exit_3_and_writes_no_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_source(monkeypatch, FakeSource(name="mystery"))
    db = tmp_path / "janus.db"
    result = _invoke(db, "--json")
    assert result.exit_code == 3, result.output
    assert "license_posture_unknown" in result.output
    assert not db.exists() or len(
        JanusStore(str(db)).query_observations_as_of("ACME", T0)
    ) == 0


def test_a_failed_entity_becomes_a_dead_letter_without_losing_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_source(monkeypatch, FakeSource(fail=("BETA",)))
    db = tmp_path / "janus.db"
    result = _invoke(db, "--json")
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["stored"] == 1
    assert payload["failed"] == 1
    assert payload["dead_letters"] == 1

    store = JanusStore(str(db))
    rows = store.connection.execute(
        "SELECT entity_id, error FROM ingestion_dead_letter"
    ).fetchall()
    assert [(row["entity_id"], row["error"]) for row in rows] == [
        ("BETA", "DataUnavailable: vendor said no")
    ]


def test_a_store_failure_is_reported_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_source(monkeypatch, FakeSource())
    original = JanusStore.insert_observations

    def fail_acme(self, observations):
        if any(observation.entity_id == "ACME" for observation in observations):
            raise RuntimeError("disk full")
        return original(self, observations)

    monkeypatch.setattr(JanusStore, "insert_observations", fail_acme)
    db = tmp_path / "janus.db"
    result = _invoke(db, "--json")
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["stored"] == 1
    assert payload["failed"] == 0
    assert payload["dead_letters"] == 0
    assert payload["store_failed"] == 1

    store = JanusStore(str(db))
    rows = store.connection.execute(
        "SELECT entity_id, error FROM ingestion_dead_letter"
    ).fetchall()
    assert [(row["entity_id"], row["error"]) for row in rows] == [
        ("ACME", "RuntimeError: disk full")
    ]


def test_ingest_then_materialize_reaches_the_market_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The two commands an operator runs in sequence: no direct store seeding.
    _patch_source(monkeypatch, SeriesSource())
    db = tmp_path / "janus.db"
    ingested = runner.invoke(
        app,
        [
            "ingest", "--source", "yfinance", "--entities", "SPY,QQQ",
            "--start", "2025-01-02", "--end", "2025-12-31", "--db", str(db),
        ],
    )
    assert ingested.exit_code == 0, ingested.output

    as_of = "2026-01-01T00:00:00+00:00"
    materialized = runner.invoke(
        app,
        [
            "features", "materialize", "--from-store",
            "--entity-id", "panel:market", "--as-of", as_of,
            "--universe", "SPY,QQQ", "--db", str(db), "--json",
        ],
    )
    assert materialized.exit_code == 0, materialized.output

    dashboard = JanusService(JanusStore(str(db))).market_panel(as_of)
    assert dashboard["regime"] in {"risk-on", "risk-off", "range", "high-vol"}
    assert 0.0 <= dashboard["breadth"]["percent_above_ma"] <= 1.0
    assert set(dashboard["indices"]) == {"SPY"}
    assert dashboard["features_hash"] == json.loads(materialized.stdout)[
        "features_hash"
    ]
