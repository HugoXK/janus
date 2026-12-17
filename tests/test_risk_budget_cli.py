"""CLI surface of the book risk budget (#134 slice 1)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

import pandas as pd
import pytest
import typer
from typer.testing import CliRunner

from janus.analysis.factors import load_panel_csv
from janus.cli import _portfolio_forecasts, _sector_map, app
from janus.portfolio.risk_budget import budget_payload, risk_budget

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


def _module_report(tmp_path, **overrides):
    """The report the CLI should be printing, computed without the CLI."""

    panel, volumes = load_panel_csv(_csv(tmp_path))
    return risk_budget(
        {"AAA": 0.9, "BBB": 0.9},
        panel,
        volumes=volumes,
        as_of=datetime.fromisoformat(AS_OF_TEXT),
        equity=1_000_000.0,
        drawdown_budget=0.15,
        horizon_days=20,
        confidence=0.95,
        max_weight=1.0,
        participation_rate=0.10,
        **overrides,
    )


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


def test_json_prints_the_payload_the_hash_covers(tmp_path) -> None:
    payload = json.loads(_invoke(*_book_args(tmp_path), "--json").stdout)

    report = _module_report(tmp_path)
    assert payload == {**budget_payload(report), "budget_hash": report.budget_hash}
    # The hash is recomputable from what the caller was handed and nothing else.
    digested = {key: value for key, value in payload.items() if key != "budget_hash"}
    assert (
        hashlib.sha256(
            json.dumps(digested, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        == payload["budget_hash"]
    )


def test_json_leaves_out_the_slice_two_keys_until_they_are_used(tmp_path) -> None:
    sectors = _sector_file(tmp_path, "symbol,sector\nAAA,tech\nBBB,tech\n")

    plain = json.loads(_invoke(*_book_args(tmp_path), "--json").stdout)
    shrunk = json.loads(
        _invoke(
            *_book_args(tmp_path),
            "--json",
            "--shrinkage",
            "0.5",
            "--sectors",
            str(sectors),
        ).stdout
    )

    assert "shrinkage_applied" not in plain and "sector_weights" not in plain
    assert shrunk["shrinkage_applied"] == 0.5
    invested = 1.0 - shrunk["cash_weight"]
    assert sum(item["weight"] for item in shrunk["sector_weights"]) == pytest.approx(
        invested
    )


def test_json_does_not_mix_panel_output_into_stdout(tmp_path) -> None:
    result = _invoke(*_book_args(tmp_path), "--json")

    assert result.exit_code == 0
    json.loads(result.stdout)  # a panel line here would make this raise
    assert "budget_hash " not in result.stdout


# --- #912: --shrinkage auto ------------------------------------------------

CCC_PATTERN = [0.005, -0.002, 0.004, -0.001]


def _csv_three(tmp_path):
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN, "CCC": CCC_PATTERN})
    path = tmp_path / "panel3.csv"
    rows = ["date,symbol,close,volume"]
    for stamp, row in prices.iterrows():
        for symbol, close in row.items():
            rows.append(f"{stamp.date().isoformat()},{symbol},{close},1000000.0")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _three_name_args(tmp_path) -> list[str]:
    return [
        "portfolio",
        "budget",
        "--prices",
        str(_csv_three(tmp_path)),
        "--as-of",
        AS_OF_TEXT,
        "--equity",
        "1000000",
        "--forecast",
        "AAA=0.8",
        "--forecast",
        "BBB=0.8",
        "--forecast",
        "CCC=0.75",
        "--max-weight",
        "1.0",
    ]


def test_cli_auto_shrinkage_matches_the_module_and_is_reproducible(tmp_path) -> None:
    args = _three_name_args(tmp_path)
    first = _invoke(*args, "--shrinkage", "auto", "--json")
    second = _invoke(*args, "--shrinkage", "auto", "--json")

    assert first.exit_code == 0, first.output
    assert first.stdout == second.stdout
    payload = json.loads(first.stdout)
    assert 0.0 < payload["shrinkage_applied"] < 1.0

    panel, volumes = load_panel_csv(str(_csv_three(tmp_path)))
    report = risk_budget(
        {"AAA": 0.8, "BBB": 0.8, "CCC": 0.75},
        panel,
        volumes=volumes,
        as_of=datetime.fromisoformat(AS_OF_TEXT),
        equity=1_000_000.0,
        drawdown_budget=0.15,
        horizon_days=20,
        confidence=0.95,
        max_weight=1.0,
        participation_rate=0.10,
        shrinkage="auto",
    )
    assert payload == {**budget_payload(report), "budget_hash": report.budget_hash}

    text = _invoke(*args, "--shrinkage", "auto")
    assert text.exit_code == 0, text.output
    assert f"shrinkage={payload['shrinkage_applied']:.6f}" in text.output


@pytest.mark.parametrize("value", ["banana", "AUTO", "1.5", "-0.1", "nan", "inf"])
def test_cli_refuses_a_shrinkage_outside_the_supported_values(
    tmp_path, value: str
) -> None:
    result = _invoke(*_book_args(tmp_path), "--shrinkage", value)

    assert result.exit_code == 2
    detail = f"{result.output}\n{result.exception}"
    assert "shrinkage" in detail.lower()
