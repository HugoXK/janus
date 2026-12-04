"""CLI surface of the book risk budget (#134 slice 1)."""

from __future__ import annotations

import pandas as pd
from typer.testing import CliRunner

from janus.cli import app

runner = CliRunner()


AS_OF_TEXT = "2026-03-02T00:00:00+00:00"

# The same two independent series the module tests use: A moves on even days,
# B on odd days, so the sample covariance is diagonal.
A_PATTERN = [0.01, 0.0, -0.01, 0.0]
B_PATTERN = [0.0, 0.02, 0.0, -0.02]


def _panel(patterns: dict[str, list[float]], *, sessions: int = 80) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-02-27", periods=sessions + 1, tz="UTC")
    columns = {}
    for symbol, pattern in patterns.items():
        returns = [pattern[index % len(pattern)] for index in range(sessions)]
        closes = [100.0]
        for change in returns:
            closes.append(closes[-1] * (1.0 + change))
        columns[symbol] = closes
    return pd.DataFrame(columns, index=dates)


def _csv(tmp_path, *, volume: float = 1.0e6):
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    path = tmp_path / "panel.csv"
    rows = ["date,symbol,close,volume"]
    for stamp, row in prices.iterrows():
        for symbol, close in row.items():
            rows.append(f"{stamp.date().isoformat()},{symbol},{close},{volume}")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _invoke(*args):
    return runner.invoke(app, list(args))


def test_cli_reports_one_line_per_name(tmp_path) -> None:
    result = _invoke(
        "portfolio",
        "budget",
        "--prices",
        str(_csv(tmp_path)),
        "--as-of",
        AS_OF_TEXT,
        "--equity",
        "1000000",
        "--forecast",
        "AAA=0.7",
        "--forecast",
        "BBB=0.6",
        "--max-weight",
        "1.0",
    )
    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if line.startswith(("AAA", "BBB"))]
    assert len(lines) == 2
    assert all(len(line.split()) == 4 for line in lines)
    assert "budget_hash" in result.output


def test_cli_requires_as_of(tmp_path) -> None:
    result = _invoke(
        "portfolio",
        "budget",
        "--prices",
        str(_csv(tmp_path)),
        "--equity",
        "1000000",
        "--forecast",
        "AAA=0.7",
    )
    assert result.exit_code == 2


def test_cli_refuses_a_bad_forecast(tmp_path) -> None:
    result = _invoke(
        "portfolio",
        "budget",
        "--prices",
        str(_csv(tmp_path)),
        "--as-of",
        AS_OF_TEXT,
        "--equity",
        "1000000",
        "--forecast",
        "AAA",
    )
    assert result.exit_code == 2
    assert "SYM=P" in result.output


def test_cli_exits_three_when_nothing_is_sizeable(tmp_path) -> None:
    result = _invoke(
        "portfolio",
        "budget",
        "--prices",
        str(_csv(tmp_path)),
        "--as-of",
        AS_OF_TEXT,
        "--equity",
        "1000000",
        "--forecast",
        "AAA=0.50",
        "--forecast",
        "BBB=0.40",
    )
    assert result.exit_code == 3
    assert "zero_edge" in result.output


def test_cli_help_states_the_sentence(tmp_path) -> None:
    result = _invoke("portfolio", "budget", "--help")
    assert result.exit_code == 0
    assert "not a return forecast" in result.output


def test_cli_refuses_a_probability_outside_the_open_unit_interval(tmp_path) -> None:
    for value in ("1.5", "nan", "inf", "-0.2", "0", "1"):
        result = _invoke(
            "portfolio",
            "budget",
            "--prices",
            str(_csv(tmp_path)),
            "--as-of",
            AS_OF_TEXT,
            "--equity",
            "1000000",
            "--forecast",
            f"AAA={value}",
        )
        assert result.exit_code == 2, (value, result.output)
        assert "--forecast" in result.output
        assert "AAA" in result.output
