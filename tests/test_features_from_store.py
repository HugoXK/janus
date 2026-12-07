"""``janus features materialize --from-store``: observations to dashboards.

The store and contract layers are pinned elsewhere. Here the bridge is tested
end to end: a visible price series becomes ``panel:market``, ``panel:sector`` or
a stock vector, a row published after ``as_of`` never contributes, and too
little history is a typed refusal instead of a zeroed board.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from typer.testing import CliRunner

from janus.cli import app
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()

START = datetime(2025, 1, 2, 23, 59, 59, tzinfo=timezone.utc)


def _days(count: int) -> list[datetime]:
    days: list[datetime] = []
    cursor = START
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _seed(db: Path, symbols: dict[str, float], count: int) -> datetime:
    store = JanusStore(str(db))
    days = _days(count)
    for symbol, base in symbols.items():
        for index, day in enumerate(days):
            close = base * (1 + 0.0004 * index) + math.sin(index / 9)
            store.insert_observation(
                Observation(
                    id=f"{symbol}:{day.date()}",
                    entity_id=symbol,
                    kind=ObservationKind.price,
                    source="fixture",
                    published_at=day,
                    value={
                        "date": day.date().isoformat(),
                        "close": round(close, 6),
                        "high": round(close * 1.01, 6),
                        "low": round(close * 0.99, 6),
                        "volume": 1000.0 + index,
                    },
                    raw_hash=f"{symbol}-{index}",
                )
            )
    return days[-1]


def _materialize(db: Path, entity: str, as_of: datetime, *extra: str):
    return runner.invoke(
        app,
        [
            "features", "materialize", "--from-store",
            "--entity-id", entity,
            "--as-of", as_of.isoformat(),
            "--db", str(db),
            "--json",
            *extra,
        ],
    )


def test_stock_vector_ignores_a_row_published_after_as_of(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    as_of = _seed(db, {"ACME": 100.0}, 30)
    store = JanusStore(str(db))
    store.insert_observation(
        Observation(
            id="ACME:future",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="fixture",
            published_at=as_of + timedelta(days=1),
            value={"date": "future", "close": 999.0},
            raw_hash="future",
        )
    )

    result = _materialize(db, "ACME", as_of)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["source_hash"]
    assert payload["features_hash"]

    dashboard = JanusService(JanusStore(str(db))).stock_dashboard(
        "ACME", as_of.isoformat()
    )
    assert dashboard is not None
    assert dashboard["close"] < 999.0
    assert dashboard["features"]["close"] < 999.0


def test_market_vector_carries_regime_breadth_volatility_and_indices(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    as_of = _seed(db, {"SPY": 500.0, "QQQ": 400.0}, 210)

    result = _materialize(
        db, "panel:market", as_of, "--universe", "SPY,QQQ", "--index", "QQQ=NDX"
    )
    assert result.exit_code == 0, result.output

    dashboard = JanusService(JanusStore(str(db))).market_panel(as_of.isoformat())
    assert dashboard["regime"] in {"risk-on", "risk-off", "range", "high-vol"}
    assert 0.0 <= dashboard["breadth"]["percent_above_ma"] <= 1.0
    assert dashboard["volatility"]["realized"] >= 0.0
    assert "percentile" in dashboard["volatility"]
    assert set(dashboard["indices"]) == {"SPY", "NDX"}
    assert dashboard["features_hash"] != "fixture-market"


def test_sector_vector_builds_one_row_per_supplied_sector(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    as_of = _seed(db, {"SPY": 500.0, "XLK": 200.0, "XLF": 45.0}, 120)

    result = _materialize(
        db,
        "panel:sector",
        as_of,
        "--sector", "XLK=Technology",
        "--sector", "XLF=Financials",
    )
    assert result.exit_code == 0, result.output

    dashboard = JanusService(JanusStore(str(db))).sector_panel(as_of.isoformat())
    assert dashboard["benchmark"] == "SPY"
    rows = dashboard["sectors"]
    assert [row["sector"] for row in rows] == ["Technology", "Financials"]
    for row in rows:
        assert row["quadrant"] in {
            "leading", "weakening", "lagging", "improving", "neutral"
        }
        assert 0.0 <= row["breadth"] <= 1.0
        assert isinstance(row["rs_ratio"], float)


def test_too_little_history_is_a_typed_refusal(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    as_of = _seed(db, {"SPY": 500.0}, 30)

    result = _materialize(db, "panel:market", as_of)
    assert result.exit_code == 2
    assert "need at least 200" in result.output
    assert "panel:market" not in result.stdout


def test_from_store_and_features_are_mutually_exclusive(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    as_of = _seed(db, {"ACME": 100.0}, 10)
    path = tmp_path / "values.json"
    path.write_text(json.dumps({"close": 100.0}), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "features", "materialize", "--from-store",
            "--entity-id", "ACME",
            "--as-of", as_of.isoformat(),
            "--features", str(path),
            "--db", str(db),
        ],
    )
    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def test_materialising_the_same_instant_is_byte_stable(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    as_of = _seed(db, {"ACME": 100.0}, 30)

    first = _materialize(db, "ACME", as_of)
    second = _materialize(db, "ACME", as_of)
    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert json.loads(first.stdout)["features_hash"] == json.loads(second.stdout)[
        "features_hash"
    ]
    assert json.loads(first.stdout)["source_hash"] == json.loads(second.stdout)[
        "source_hash"
    ]


def test_a_symbol_without_visible_prices_fails_the_whole_sector_vector(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    as_of = _seed(db, {"SPY": 500.0, "XLK": 200.0}, 120)

    result = _materialize(
        db,
        "panel:sector",
        as_of,
        "--sector", "XLK=Technology",
        "--sector", "XLF=Financials",
    )
    assert result.exit_code == 2
    assert "XLF (0 rows)" in result.output


def test_duplicate_sector_labels_are_refused(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    as_of = _seed(db, {"SPY": 500.0, "XLK": 200.0, "XLF": 45.0}, 120)

    result = _materialize(
        db,
        "panel:sector",
        as_of,
        "--sector", "XLK=Technology",
        "--sector", "XLF=Technology",
    )
    assert result.exit_code == 2
    assert "duplicate label 'Technology'" in result.output
