from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.config import Settings
from janus.data.base import DataUnavailable
from janus.data.registry import SourceUnavailable, build_source
from janus.data.yfinance_source import YFinanceSource
from janus.memory.store import JanusStore

START = datetime(2026, 2, 2, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 2, 2, 23, 59, 59, tzinfo=timezone.utc)


def _intraday_frame() -> pd.DataFrame:
    index = pd.to_datetime(
        [
            "2026-02-02 09:30:00",
            "2026-02-02 09:35:00",
            "2026-02-02 09:40:00",
        ]
    ).tz_localize("America/New_York")
    return pd.DataFrame(
        {
            "Open": [100.0, 101.0, 102.0],
            "High": [101.0, 102.0, 103.0],
            "Low": [99.0, 100.0, 101.0],
            "Close": [100.5, 101.5, 102.5],
            "Adj Close": [100.0, 101.0, 102.0],
            "Volume": [1000.0, 1200.0, 900.0],
        },
        index=index,
    )


def test_a_five_minute_bar_is_stamped_at_its_close_in_utc() -> None:
    source = YFinanceSource(
        history_fetcher=lambda ticker, start, end: _intraday_frame(),
        interval="5m",
    )

    rows = source.fetch("AAPL", START, END)

    assert len(rows) == 3
    first = rows[0]
    # 09:30 New York is 14:30 UTC; a five-minute bar closes at 14:35 UTC.
    assert first.published_at == datetime(2026, 2, 2, 14, 35, tzinfo=timezone.utc)
    assert first.id == "yfinance:price:AAPL:2026-02-02T14:35:00Z"
    assert first.value["interval"] == "5m"
    assert first.value["timestamp"] == "2026-02-02T14:35:00Z"
    assert first.value["close"] == 100.5


def test_a_bar_outside_the_requested_window_is_dropped() -> None:
    source = YFinanceSource(
        history_fetcher=lambda ticker, start, end: _intraday_frame(),
        interval="5m",
    )
    start = datetime(2026, 2, 2, 14, 38, tzinfo=timezone.utc)

    rows = source.fetch("AAPL", start, END)

    assert [row.published_at.minute for row in rows] == [40, 45]


def test_a_naive_vendor_index_is_read_in_the_exchange_zone() -> None:
    frame = _intraday_frame().tz_localize(None)
    source = YFinanceSource(
        history_fetcher=lambda ticker, start, end: frame,
        interval="15m",
        market_zone="America/New_York",
    )

    first = source.fetch("AAPL", START, END)[0]

    assert first.published_at == datetime(2026, 2, 2, 14, 45, tzinfo=timezone.utc)


def test_a_daily_bar_keeps_its_end_of_day_semantics() -> None:
    frame = _intraday_frame().tz_localize(None)
    source = YFinanceSource(history_fetcher=lambda ticker, start, end: frame)

    first = source.fetch("AAPL", START, END)[0]

    assert first.published_at == datetime(2026, 2, 2, 23, 59, 59, tzinfo=timezone.utc)
    assert first.id == "yfinance:price:AAPL:2026-02-02"
    assert first.value["interval"] == "1d"


def test_an_unknown_interval_is_refused_before_a_fetch() -> None:
    with pytest.raises(DataUnavailable, match="unsupported interval"):
        YFinanceSource(interval="3m")


def test_registry_passes_the_interval_only_to_yfinance() -> None:
    settings = Settings(home=Path("/tmp/janus-intraday-test"))

    source = build_source("yfinance", settings, interval="5m")

    assert isinstance(source, YFinanceSource)
    assert source.interval == "5m"
    with pytest.raises(SourceUnavailable, match="does not support --interval"):
        build_source("fred", settings, interval="5m")


def test_cli_refuses_an_unknown_interval_as_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    result = CliRunner().invoke(
        app,
        [
            "ingest",
            "--source",
            "yfinance",
            "--entities",
            "AAPL",
            "--start",
            "2026-02-02",
            "--end",
            "2026-02-02",
            "--interval",
            "3m",
        ],
    )

    assert result.exit_code == 2
    # typer writes BadParameter to stderr; click's mix_stderr decides which
    # attribute owns it, so read the message where it actually went.
    message = result.output + result.stderr  # type: ignore[attr-defined]
    assert "unsupported interval" in message


def _intraday_store(tmp_path: Path) -> JanusStore:
    """A store that holds only the three 5-minute bars from ``_intraday_frame``."""

    source = YFinanceSource(
        history_fetcher=lambda ticker, start, end: _intraday_frame(),
        interval="5m",
    )
    store = JanusStore(str(tmp_path / "janus.db"))
    for observation in source.fetch("AAPL", START, END):
        store.insert_observation(observation)
    return store


def test_the_daily_frame_refuses_an_intraday_only_store(tmp_path: Path) -> None:
    from janus.analysis.bars import IntradayGrainError
    from janus.analysis.panel_features import price_frame

    store = _intraday_store(tmp_path)

    with pytest.raises(IntradayGrainError, match="5m"):
        price_frame(store, "AAPL", datetime(2026, 2, 3, tzinfo=timezone.utc))


def test_materialize_refuses_intraday_bars_instead_of_collapsing_them(
    tmp_path: Path,
) -> None:
    _intraday_store(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "features",
            "materialize",
            "--from-store",
            "--entity-id",
            "AAPL",
            "--as-of",
            "2026-02-03T00:00:00+00:00",
            "--db",
            str(tmp_path / "janus.db"),
        ],
    )

    assert result.exit_code == 2, result.output + result.stderr  # type: ignore[attr-defined]
    message = result.output + result.stderr  # type: ignore[attr-defined]
    assert "intraday-grain" in message
    assert "5m" in message
    # The refusal must not leave a half-written vector behind.
    assert "materialized" not in result.output


def test_daily_rows_that_name_their_interval_still_build_a_frame(
    tmp_path: Path,
) -> None:
    from janus.analysis.panel_features import price_frame

    source = YFinanceSource(
        history_fetcher=lambda ticker, start, end: _intraday_frame(),
        interval="1d",
    )
    store = JanusStore(str(tmp_path / "janus.db"))
    for observation in source.fetch("AAPL", START, END):
        store.insert_observation(observation)

    frame = price_frame(store, "AAPL", datetime(2026, 2, 3, tzinfo=timezone.utc))

    assert len(frame) == 1


def test_an_unknown_market_zone_is_refused_at_construction() -> None:
    with pytest.raises(DataUnavailable, match="market_zone"):
        YFinanceSource(
            history_fetcher=lambda ticker, start, end: _intraday_frame(),
            interval="5m",
            market_zone="America/New_Yrok",
        )
