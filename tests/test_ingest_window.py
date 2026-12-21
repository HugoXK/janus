"""Rolling-window ingestion (#924).

The CLI layer is pinned here: ``janus ingest --as-of/--lookback-hours`` turns a
cut into ``ingest_window(T, H)`` and keeps the existing scheduler path.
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
