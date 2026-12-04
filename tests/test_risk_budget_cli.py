"""CLI surface of the book risk budget (#134 slice 1)."""

from __future__ import annotations

import pandas as pd
import pytest
import typer
from typer.testing import CliRunner

from janus.cli import _portfolio_forecasts, _sector_map, app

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
    # Pin the width: rich wraps and elides panels to the terminal, and the
    # help assertions are about the sentences, not about where CI breaks a
    # line. A wrapped or truncated panel is a different string, not a
    # different behaviour.
    return runner.invoke(app, list(args), env={"COLUMNS": "200"})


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


def test_cli_refuses_the_removed_json_flag(tmp_path) -> None:
    """`--json` is a slice-2 non-goal (#134); the flag must not exist yet."""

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
        "--json",
    )

    assert result.exit_code == 2
    assert "no such option" in result.output.lower()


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
    # rich wraps the panel at the terminal width, so the sentence is compared
    # with its newlines collapsed; CI's width is not the local width.
    assert "not a return forecast" in " ".join(result.output.split())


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


@pytest.mark.parametrize("value", ["1.5", "nan", "inf", "-0.2", "0", "1"])
def test_the_parser_refuses_a_probability_outside_the_open_unit_interval(
    value: str,
) -> None:
    """The refusal names the option and the symbol, independent of rendering.

    The CLI-level test above pins the exit code; this one pins the message.
    Reading the message out of rich's rendered panel made the assertion depend
    on the terminal width CI happens to have (a wrapped or elided panel is a
    different string, not a different behaviour), so the message is asserted
    where it is raised.
    """

    with pytest.raises(typer.BadParameter) as raised:
        _portfolio_forecasts([f"AAA={value}"])

    message = str(raised.value)
    assert "--forecast" in message
    assert "AAA" in message
    assert "must be in (0, 1)" in message


# --- slice 2 surface: --shrinkage and --sectors ----------------------------


def _sector_file(tmp_path, text: str):
    path = tmp_path / "sectors.csv"
    path.write_text(text, encoding="utf-8")
    return path


def _book_args(tmp_path) -> list[str]:
    return [
        "portfolio",
        "budget",
        "--prices",
        str(_csv(tmp_path)),
        "--as-of",
        AS_OF_TEXT,
        "--equity",
        "1000000",
        "--forecast",
        "AAA=0.9",
        "--forecast",
        "BBB=0.9",
        "--max-weight",
        "1.0",
    ]


def test_cli_prints_the_shrinkage_it_used_and_the_identity_holds(tmp_path) -> None:
    plain = _invoke(*_book_args(tmp_path))
    shrunk = _invoke(*_book_args(tmp_path), "--shrinkage", "0.5")

    assert plain.exit_code == 0, plain.output
    assert shrunk.exit_code == 0, shrunk.output
    assert "shrinkage=0.000000" in plain.output
    assert "shrinkage=0.500000" in shrunk.output
    assert plain.output != shrunk.output


def test_cli_prints_one_line_per_sector(tmp_path) -> None:
    sectors = _sector_file(tmp_path, "symbol,sector\nAAA,tech\nBBB,energy\n")
    result = _invoke(*_book_args(tmp_path), "--sectors", str(sectors))

    assert result.exit_code == 0, result.output
    assert "sector energy " in result.output
    assert "sector tech " in result.output


def test_cli_refuses_a_sector_file_that_cannot_place_a_name(tmp_path) -> None:
    sectors = _sector_file(tmp_path, "symbol,sector\nAAA,tech\n")
    result = _invoke(*_book_args(tmp_path), "--sectors", str(sectors))

    assert result.exit_code == 2
    detail = f"{result.output}\n{result.exception}"
    assert "missing a sector for BBB" in detail


def test_cli_refuses_a_sector_file_without_the_columns(tmp_path) -> None:
    sectors = _sector_file(tmp_path, "ticker,group\nAAA,tech\n")
    result = _invoke(*_book_args(tmp_path), "--sectors", str(sectors))

    assert result.exit_code == 2
    # Assert the exception, not the rendered panel: rich elides the message at
    # CI's terminal width and a truncated panel is not a different refusal.
    with pytest.raises(typer.BadParameter, match="needs symbol,sector columns"):
        _sector_map(sectors)
