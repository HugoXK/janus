from __future__ import annotations

import math
from datetime import datetime, time, timedelta, timezone

from typer.testing import CliRunner

from janus import __version__
from janus.analysis.feature_store import FeatureStore
from janus.cli import app
from janus.contracts import SCHEMA_VERSION
from janus.data.base import DataSource
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()


class _FakePrices(DataSource):
    """A deterministic daily source for the real-first-run test."""

    name = "yfinance"
    sessions = 260

    def fetch(
        self, entity_id: str, start: datetime, end: datetime
    ) -> list[Observation]:
        seed = sum(ord(char) for char in entity_id)
        session = end.date()
        sessions = []
        while len(sessions) < self.sessions:
            if session.weekday() < 5:
                sessions.append(session)
            session -= timedelta(days=1)
        sessions.reverse()
        rows: list[Observation] = []
        price = 80.0 + seed % 40
        for index, day in enumerate(sessions):
            price *= 1.0 + 0.0008 + 0.006 * math.sin((index + seed) / 11)
            stamp = datetime.combine(day, time(23, 59, 59), tzinfo=timezone.utc)
            rows.append(
                Observation(
                    id=f"{entity_id}-{day.isoformat()}",
                    entity_id=entity_id,
                    kind=ObservationKind.price,
                    source="yfinance",
                    published_at=stamp,
                    value={
                        "open": price * 0.998,
                        "high": price * 1.004,
                        "low": price * 0.996,
                        "close": price,
                        "volume": 1_000_000 + index,
                    },
                    raw_hash=f"{entity_id}-{day.isoformat()}",
                    raw_uri=f"fake:{entity_id}:{day.isoformat()}",
                )
            )
        return rows


def test_quickstart_initialises_a_fresh_store(tmp_path) -> None:
    path = tmp_path / "janus.db"

    result = runner.invoke(app, ["quickstart", "--db", str(path)])

    assert result.exit_code == 0, result.output
    assert "Janus quickstart" in result.output
    assert f"version:      {__version__} (schema {SCHEMA_VERSION})" in result.output
    assert f"database:     {path}" in result.output
    assert "observations: 0" in result.output
    assert "janus serve --db" in result.output
    assert path.exists()


def test_quickstart_serve_continues_into_the_local_api(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    calls: dict[str, object] = {}

    def fake_serve(**kwargs: object) -> None:
        calls.update(kwargs)

    monkeypatch.setattr("janus.cli.serve", fake_serve)

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--db",
            str(path),
            "--serve",
            "--host",
            "127.0.0.1",
            "--port",
            "8899",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == {
        "host": "127.0.0.1",
        "port": 8899,
        "db": str(path),
        "team_tokens": None,
        "audit_log": None,
    }


def test_quickstart_open_implies_serve(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    served: dict[str, object] = {}
    opened: list[str] = []

    monkeypatch.setattr(
        "janus.cli.serve",
        lambda **kwargs: served.update(kwargs),
    )
    monkeypatch.setattr("janus.cli.webbrowser.open", opened.append)

    result = runner.invoke(
        app,
        ["quickstart", "--db", str(path), "--open", "--port", "8899"],
    )

    assert result.exit_code == 0, result.output
    assert served["port"] == 8899
    assert opened == ["http://127.0.0.1:8899/"]
    assert "--open starts the local API too" in result.output


def test_quickstart_is_idempotent_and_reports_existing_rows(tmp_path) -> None:
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    store.insert_observation(
        Observation(
            id="price-1",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="test",
            published_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            value={"close": 10.0},
            raw_hash="0" * 64,
        )
    )
    store.close()

    first = runner.invoke(app, ["quickstart", "--db", str(path)])
    second = runner.invoke(app, ["quickstart", "--db", str(path)])

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert "observations: 1" in first.output
    assert "observations: 1" in second.output
    assert "The store is empty" not in first.output


def test_quickstart_real_materializes_the_console_panels(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "janus.data.registry.build_source", lambda *args, **kwargs: _FakePrices()
    )
    path = tmp_path / "janus.db"
    argv = [
        "quickstart",
        "--real",
        "--db",
        str(path),
        "--start",
        "2025-01-01",
        "--end",
        "2026-01-02",
        "--no-stocks",
    ]

    first = runner.invoke(app, argv)

    assert first.exit_code == 0, first.output
    assert "panel:market" in first.output
    assert "panel:sector" in first.output
    store = JanusStore(path)
    try:
        features = FeatureStore(store)
        cut = datetime(2026, 1, 3, tzinfo=timezone.utc)
        market = features.snapshot("panel:market", cut)
        sector = features.snapshot("panel:sector", cut)
    finally:
        store.close()
    assert market is not None
    assert market["features"]["regime"]
    assert sector is not None
    assert sector["features"]["benchmark"] == "SPY"

    # The newest visible row is the materialization instant, so the same rows
    # produce the same vector on a second run instead of a revision conflict.
    second = runner.invoke(app, argv)
    assert second.exit_code == 0, second.output
    assert "panel:market" in second.output


def test_quickstart_chooses_the_newest_row_visible_at_the_clock(tmp_path) -> None:
    from janus.cli import _latest_price_as_of

    path = tmp_path / "janus.db"
    store = JanusStore(path)
    try:
        for day in ("2026-01-02", "2026-01-05"):
            store.insert_observation(
                Observation(
                    id=f"price-{day}",
                    entity_id="SPY",
                    kind=ObservationKind.price,
                    source="test",
                    published_at=datetime.fromisoformat(
                        f"{day}T23:59:59+00:00"
                    ),
                    value={"close": 100.0},
                    raw_hash=f"price-{day}",
                )
            )
        ceiling = datetime(2026, 1, 3, tzinfo=timezone.utc)
        stamp = _latest_price_as_of(
            store, ["SPY"], ceiling, ceiling=ceiling
        )
    finally:
        store.close()

    # The 5 Jan bar is stamped later than the clock; a panel materialized at it
    # would be invisible to the console's default as_of=now read.
    assert stamp == datetime(2026, 1, 2, 23, 59, 59, tzinfo=timezone.utc)


def test_quickstart_real_honours_entities_and_adds_the_benchmark(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "janus.data.registry.build_source", lambda *args, **kwargs: _FakePrices()
    )
    path = tmp_path / "janus.db"

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--real",
            "--db",
            str(path),
            "--entities",
            "QQQ",
            "--start",
            "2025-01-01",
            "--end",
            "2026-01-02",
            "--no-stocks",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "entities:      QQQ, SPY" in result.output
    assert "panel:sector   skipped: no sector ETF in --entities" in result.output
    store = JanusStore(path)
    try:
        market = FeatureStore(store).snapshot(
            "panel:market", datetime(2026, 1, 3, tzinfo=timezone.utc)
        )
    finally:
        store.close()
    assert market is not None
    assert "SPY" in market["features"]["indices"]


def test_quickstart_real_names_an_insufficient_history_refusal(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))

    class _ShortPrices(_FakePrices):
        sessions = 40

    monkeypatch.setattr(
        "janus.data.registry.build_source", lambda *args, **kwargs: _ShortPrices()
    )

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--real",
            "--db",
            str(tmp_path / "janus.db"),
            "--start",
            "2025-01-01",
            "--end",
            "2026-01-02",
            "--no-stocks",
        ],
    )

    assert result.exit_code == 2
    text = result.output + (getattr(result, "stderr", "") or "")
    assert "error [panel:market]" in text
    assert "panel:sector" not in text


def test_quickstart_real_names_a_missing_source_credential(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))

    def refuse(*args, **kwargs):
        from janus.data.registry import SourceUnavailable

        raise SourceUnavailable("tiingo needs TIINGO_API_KEY")

    monkeypatch.setattr("janus.data.registry.build_source", refuse)

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--real",
            "--source",
            "tiingo",
            "--db",
            str(tmp_path / "janus.db"),
        ],
    )

    assert result.exit_code == 2
    text = result.output + (getattr(result, "stderr", "") or "")
    assert "error [source]" in text
    assert "TIINGO_API_KEY" in text


def test_quickstart_real_names_the_missing_data_extra(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))

    def refuse(*args, **kwargs):
        from janus.data.registry import SourceUnavailable

        raise SourceUnavailable(
            "yfinance is not installed; install janus-market[data]"
        )

    monkeypatch.setattr("janus.data.registry.build_source", refuse)

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--real",
            "--db",
            str(tmp_path / "janus.db"),
            "--start",
            "2025-01-01",
            "--end",
            "2026-01-02",
        ],
    )

    assert result.exit_code == 2
    text = result.output + (getattr(result, "stderr", "") or "")
    assert "uv sync --extra data" in text
    assert "panel:market" not in text



class _FlakyPrices(_FakePrices):
    """A source that refuses two sector symbols on every attempt."""

    def fetch(self, entity_id, start, end):  # type: ignore[no-untyped-def]
        if entity_id in {"XLV", "XLY"}:
            raise RuntimeError("upstream refused")
        return super().fetch(entity_id, start, end)


def test_quickstart_real_still_draws_the_desk_after_a_partial_ingest(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "janus.data.registry.build_source", lambda *args, **kwargs: _FlakyPrices()
    )
    path = tmp_path / "janus.db"

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--real",
            "--db",
            str(path),
            "--start",
            "2025-01-01",
            "--end",
            "2026-01-02",
            "--no-stocks",
        ],
    )

    # A flaky symbol must not cost the reader the whole first run: the panels
    # are materialized from the rows that were stored, and the failure stays
    # visible with the exact retry command.
    assert result.exit_code == 0, result.output
    assert "2 failed" in result.output
    assert "warning:" in result.output
    assert "retry later:   janus ingest --source yfinance --entities XLV,XLY" in (
        result.output
    )
    assert "panel:market   " in result.output
    assert "panel:sector   " in result.output

    store = JanusStore(path)
    try:
        features = FeatureStore(store)
        cut = datetime(2026, 1, 3, tzinfo=timezone.utc)
        assert features.snapshot("panel:market", cut) is not None
        sector = features.snapshot("panel:sector", cut)
    finally:
        store.close()
    assert sector is not None
    names = {row["sector"] for row in sector["features"]["sectors"]}
    assert "Health Care" not in names
    assert "Consumer Discretionary" not in names
    assert "Technology" in names


def test_quickstart_real_drops_a_thin_sector_instead_of_failing(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    refused: set[str] = set()
    first_pass = {"XLB", "XLC", "XLRE", "XLV", "XLY"}

    class _ThinRetry(_FakePrices):
        """Five symbols 429 once; the retry restores all but a thin one."""

        def fetch(self, entity_id, start, end):  # type: ignore[no-untyped-def]
            if entity_id in first_pass and entity_id not in refused:
                refused.add(entity_id)
                raise RuntimeError("rate limited")
            if entity_id == "XLRE":
                # The retry succeeded, but only 33 daily rows came back. That is
                # below the 84-close rotation window, so the sector is dropped
                # by name while the other ten still draw.
                self.sessions = 33
            return super().fetch(entity_id, start, end)

    monkeypatch.setattr(
        "janus.data.registry.build_source", lambda *args, **kwargs: _ThinRetry()
    )
    path = tmp_path / "janus.db"

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--real",
            "--db",
            str(path),
            "--start",
            "2025-01-01",
            "--end",
            "2026-01-02",
            "--no-stocks",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "error [panel:sector]" not in result.output
    assert "panel:sector   dropped: XLRE (33 of 84)" in result.output
    assert "panel:market   " in result.output
    assert "panel:sector   " in result.output

    store = JanusStore(path)
    try:
        sector = FeatureStore(store).snapshot(
            "panel:sector", datetime(2026, 1, 3, tzinfo=timezone.utc)
        )
    finally:
        store.close()
    assert sector is not None
    names = {row["sector"] for row in sector["features"]["sectors"]}
    assert "Real Estate" not in names
    assert "Technology" in names


def test_quickstart_real_second_run_survives_a_total_fetch_failure(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    mode = {"fail": False}

    class _MaybeFails(_FakePrices):
        def fetch(self, entity_id, start, end):  # type: ignore[no-untyped-def]
            if mode["fail"]:
                raise RuntimeError("rate limited")
            return super().fetch(entity_id, start, end)

    monkeypatch.setattr(
        "janus.data.registry.build_source", lambda *args, **kwargs: _MaybeFails()
    )
    path = tmp_path / "janus.db"
    argv = [
        "quickstart",
        "--real",
        "--db",
        str(path),
        "--start",
        "2025-01-01",
        "--end",
        "2026-01-02",
        "--no-stocks",
    ]

    first = runner.invoke(app, argv)
    assert first.exit_code == 0, first.output

    # A second run whose every fetch fails still has a drawable desk: the hard
    # abort is for an empty store, not for a pass that stored no new row.
    mode["fail"] = True
    second = runner.invoke(app, argv)

    assert second.exit_code == 0, second.output
    assert "note:          source stored nothing new" in second.output
    assert "continuing with the rows already in the store" in second.output
    assert "panel:market   " in second.output


def test_quickstart_real_names_a_store_failure_and_keeps_no_partial_batch(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "janus.data.registry.build_source", lambda *args, **kwargs: _FakePrices()
    )
    real_insert = JanusStore.insert_observations

    def exploding(self, observations):  # type: ignore[no-untyped-def]
        rows = list(observations)
        if rows and rows[0].entity_id == "XLB":
            raise RuntimeError("disk full")
        return real_insert(self, rows)

    monkeypatch.setattr(JanusStore, "insert_observations", exploding)
    path = tmp_path / "janus.db"

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--real",
            "--db",
            str(path),
            "--start",
            "2025-01-01",
            "--end",
            "2026-01-02",
            "--no-stocks",
        ],
    )

    text = result.output + (getattr(result, "stderr", "") or "")
    # A local write failure is not a source refusal: name what was written and
    # what was rejected, exit 1 deliberately, and do not draw a desk from a
    # run that has rejected entities.
    assert result.exit_code == 1, text
    assert "error [store]" in text
    assert "1 entity(s) were rejected by the store" in text
    assert f"{13 * _FakePrices.sessions} observation(s) were already written" in text
    assert "no partial history was kept" not in text
    assert "fix the source" not in text
    assert "panel:market" not in text
    store = JanusStore(path)
    try:
        cut = datetime(2026, 1, 3, tzinfo=timezone.utc)
        assert store.count_observations_as_of("XLB", cut) == 0
        assert store.count_observations_as_of("SPY", cut) == 260
    finally:
        store.close()


_DSN = "postgresql://u:hunter2@db.example:5432/janus"
_REDACTED_DSN = "postgresql://db.example:5432/janus"


def test_quickstart_redacts_a_configured_dsn_password(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_DSN", _DSN)

    def fake_open_store(_db: object) -> JanusStore:
        return JanusStore(tmp_path / "fake.db")

    monkeypatch.setattr("janus.cli._open_store", fake_open_store)

    result = runner.invoke(app, ["quickstart"])

    assert result.exit_code == 0, result.output
    assert f"database:     {_REDACTED_DSN}" in result.output
    assert "db.example:5432" in result.output
    assert "hunter2" not in result.output
    assert _DSN not in result.output


def test_quickstart_keeps_an_explicit_db_verbatim_with_a_dsn_configured(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JANUS_DSN", _DSN)
    path = tmp_path / "x.db"

    result = runner.invoke(app, ["quickstart", "--db", str(path)])

    assert result.exit_code == 0, result.output
    assert f"database:     {path}" in result.output
    assert "hunter2" not in result.output
    assert path.exists()


def test_quickstart_default_sqlite_path_is_unchanged(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    monkeypatch.delenv("JANUS_DB", raising=False)
    monkeypatch.delenv("JANUS_DSN", raising=False)

    result = runner.invoke(app, ["quickstart"])

    assert result.exit_code == 0, result.output
    assert f"database:     {tmp_path / 'janus.db'}" in result.output
