"""#123 — `janus macro betas` command surface."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()
UTC = timezone.utc
AS_OF = "2025-05-07T00:00:00Z"
SESSIONS = pd.date_range("2025-01-01", periods=90, freq="B")
VALUES = (4.0, 4.10, 4.05, 4.25, 4.20)
RELEASES = (
    datetime(2025, 1, 10, tzinfo=UTC),
    datetime(2025, 2, 10, tzinfo=UTC),
    datetime(2025, 3, 10, tzinfo=UTC),
    datetime(2025, 4, 10, tzinfo=UTC),
    datetime(2025, 5, 1, tzinfo=UTC),
)


def _seed_macro(path: Path) -> Path:
    store = JanusStore(path)
    for index, (published, value) in enumerate(zip(RELEASES, VALUES)):
        store.insert_observation(
            Observation(
                id=f"dgs-{index}",
                entity_id="DGS10",
                kind=ObservationKind.macro,
                source="fred",
                published_at=published,
                observed_at=published,
                value={"series_id": "DGS10", "date": published.date().isoformat(), "value": value},
                unit="percent",
                raw_hash=f"hash:dgs-{index}",
            )
        )
    return path


def _panel(path: Path, *, sessions: int = 90) -> Path:
    index = SESSIONS[:sessions]
    factor_change = np.zeros(len(index))
    for position, day in enumerate(index):
        known = [value for value, release in zip(VALUES[1:], RELEASES[1:]) if release.date() <= day.date()]
        factor_change[position] = known[-1] - VALUES[0] if known else 0.0
    rows = []
    for symbol, scale in (("AAA", 2.0), ("BBB", -1.0)):
        returns = scale * factor_change / 100.0 + 0.0005 * np.sin(np.arange(len(index)))
        closes = 100.0 * np.cumprod(1.0 + returns)
        for day, close in zip(index, closes):
            rows.append(
                {
                    "date": day.strftime("%Y-%m-%d"),
                    "symbol": symbol,
                    "close": round(float(close), 8),
                    "volume": 1000000.0,
                }
            )
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def _invoke(db: Path, panel: Path, *extra: str):
    return runner.invoke(
        app,
        [
            "macro",
            "betas",
            "--input",
            str(panel),
            "--factor",
            "rates=DGS10",
            "--as-of",
            AS_OF,
            "--db",
            str(db),
            *extra,
        ],
    )


def _combined(result) -> str:
    return (result.output or "") + (getattr(result, "stderr", "") or "")


def test_text_output_lists_entity_factor(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")

    result = _invoke(db, panel)

    assert result.exit_code == 0, _combined(result)
    assert "entity AAA rates beta=" in result.output
    assert "status=ok" in result.output
    assert "beta_hash " in result.output
    assert "n=" in result.output


def test_json_carries_provenance_and_hash(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")

    result = _invoke(db, panel, "--json")

    assert result.exit_code == 0, _combined(result)
    payload = json.loads(result.output)
    assert payload["provenance"]["factors"][0]["series_id"] == "DGS10"
    assert payload["provenance"]["factors"][0]["transform"] == "diff"
    assert payload["provenance"]["not_a_forecast"]
    assert payload["beta_hash"]
    assert {row["name"] for row in payload["rows"]} == {"AAA", "BBB"}


def test_prices_alias_is_accepted(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")

    result = runner.invoke(
        app,
        [
            "macro",
            "betas",
            "--prices",
            str(panel),
            "--factor",
            "rates=DGS10",
            "--as-of",
            AS_OF,
            "--db",
            str(db),
        ],
    )

    assert result.exit_code == 0, _combined(result)
    assert "entity AAA rates" in result.output


@pytest.mark.parametrize(
    "extra",
    [
        ("--transform", "usd=pct"),
        ("--transform", "rates=level"),
        ("--window", "1"),
        ("--mode", "latest"),
    ],
)
def test_usage_errors_exit_2(tmp_path: Path, extra: tuple) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")

    result = _invoke(db, panel, *extra)

    assert result.exit_code == 2, _combined(result)


def test_factor_without_equals_and_naive_as_of_exit_2(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")

    bad_factor = runner.invoke(
        app,
        ["macro", "betas", "--input", str(panel), "--factor", "rates", "--as-of", AS_OF,
         "--db", str(db)],
    )
    naive = runner.invoke(
        app,
        ["macro", "betas", "--input", str(panel), "--factor", "rates=DGS10",
         "--as-of", "2025-05-07T00:00:00", "--db", str(db)],
    )
    both = runner.invoke(
        app,
        ["macro", "betas", "--input", str(panel), "--prices", str(panel),
         "--factor", "rates=DGS10", "--as-of", AS_OF, "--db", str(db)],
    )

    assert bad_factor.exit_code == 2
    assert naive.exit_code == 2
    assert both.exit_code == 2


def test_unknown_series_exits_3(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")

    result = runner.invoke(
        app,
        ["macro", "betas", "--input", str(panel), "--factor", "rates=NOPE",
         "--as-of", AS_OF, "--db", str(db)],
    )

    assert result.exit_code == 3
    assert "unknown macro series NOPE" in _combined(result)


def test_all_rows_insufficient_exits_3(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv", sessions=20)

    result = _invoke(db, panel)

    assert result.exit_code == 3, _combined(result)
    assert "status=insufficient_history" in result.output
    assert "no estimable rows: 0 of 2" in _combined(result)


def test_stale_factor_warns_on_stderr(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")

    result = _invoke(db, panel, "--max-staleness-days", "3")

    assert result.exit_code == 0, _combined(result)
    assert "stale" in _combined(result)


def test_sector_file_adds_sector_rows(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")
    sector_file = tmp_path / "sectors.csv"
    sector_file.write_text("symbol,sector\nAAA,tech\nBBB,energy\n", encoding="utf-8")

    result = _invoke(db, panel, "--sector-file", str(sector_file))

    assert result.exit_code == 0, _combined(result)
    assert "sector tech rates" in result.output
    assert "sector energy rates" in result.output


def test_bad_sector_file_exits_2(tmp_path: Path) -> None:
    db = _seed_macro(tmp_path / "janus.db")
    panel = _panel(tmp_path / "panel.csv")
    broken = tmp_path / "sectors.csv"
    broken.write_text("symbol\nAAA\n", encoding="utf-8")
    unknown = tmp_path / "unknown.csv"
    unknown.write_text("symbol,sector\nAAA,tech\nBBB,tech\nZZZ,tech\n", encoding="utf-8")

    missing_column = _invoke(db, panel, "--sector-file", str(broken))
    unknown_symbol = _invoke(db, panel, "--sector-file", str(unknown))

    assert missing_column.exit_code == 2
    assert unknown_symbol.exit_code == 2
    assert "ZZZ" in _combined(unknown_symbol)
