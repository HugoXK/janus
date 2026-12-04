from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.ledger import PredictionLedger
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

runner = CliRunner()

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SETTLED = T0 + timedelta(days=30)
OUTER = {"0.10": -0.02, "0.90": 0.02}


def _plain(output: str) -> str:
    """Drop ANSI escapes and Rich's box glyphs before comparing rendered text.

    Typer prints a usage error through Rich, which styles the option name as
    separate spans, so ``--min-n`` can arrive in pieces and a raw substring
    assertion fails in CI while passing locally. Same helper as
    ``tests/test_macro.py:265``.
    """

    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    text = "".join(char for char in text if char not in "│╭╮╰╯─")
    return " ".join(text.split())


def _seed(path: Path) -> tuple[JanusStore, str]:
    store = JanusStore(path)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME trend continues",
        horizon="1M",
        as_of=T0,
    )
    return store, thesis.id


def _record(
    store: JanusStore,
    thesis_id: str,
    *,
    quantiles=None,
    horizon: str = "1M",
    as_of: datetime = T0,
) -> str:
    prediction = PredictionLedger(store).record(
        thesis_id=thesis_id,
        target="direction",
        horizon=horizon,
        as_of=as_of,
        model_version="quantile-v1",
        features_hash="features",
        probability=0.6,
        quantiles=quantiles,
    )
    return prediction.id


def _settle(
    store: JanusStore,
    prediction_id: str,
    start: float,
    end: float,
    *,
    realized_at: datetime = SETTLED,
) -> None:
    PredictionLedger(store).settle(
        prediction_id,
        realized_value={"direction": "up", "start_price": start, "end_price": end},
        source="test",
        realized_at=realized_at,
    )


def _five(store: JanusStore, thesis_id: str) -> None:
    # Returns -0.01, 0.0, +0.015, +0.03, -0.05: three inside (-0.02, 0.02).
    for end in (99.0, 100.0, 101.5, 103.0, 95.0):
        prediction_id = _record(store, thesis_id, quantiles=OUTER)
        _settle(store, prediction_id, 100.0, end)


def test_coverage_matches_the_pinned_wilson_fixture(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    _five(store, thesis_id)
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    stat = payload["by_level"]["0.100000-0.900000"]
    assert stat["n"] == 5
    assert stat["hits"] == 3
    assert stat["coverage"] == 0.6
    assert stat["nominal"] == 0.8
    assert stat["wilson_lo"] == 0.230724
    assert stat["wilson_hi"] == 0.882379
    assert stat["verdict"] == "insufficient"
    assert payload["rows_examined"] == 5
    assert payload["rows_used"] == 5
    assert payload["skipped"] == []
    assert payload["by_horizon"]["1M"]["0.100000-0.900000"]["n"] == 5
    # Every input to the statistic travels in the panel, so it can be redone.
    assert payload["tolerance"] == 0.05
    assert payload["wilson_z"] == 1.959963984540054

    overridden = runner.invoke(app, ["forecast", "coverage", "--min-n", "5", "--json"])
    assert overridden.exit_code == 0, overridden.output
    assert (
        json.loads(overridden.output)["by_level"]["0.100000-0.900000"]["verdict"] == "off"
    )


def test_unpriceable_rows_are_skipped_not_dropped(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    _five(store, thesis_id)
    bare = _record(store, thesis_id, quantiles=OUTER)
    PredictionLedger(store).settle(
        bare,
        realized_value={"direction": "up"},
        source="test",
        realized_at=SETTLED,
    )
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rows_examined"] == 6
    assert payload["rows_used"] == 5
    assert payload["skipped"] == [
        {"prediction_id": bare, "reason": "missing_price_pair"}
    ]
    assert payload["by_level"]["0.100000-0.900000"]["n"] == 5


def test_one_level_is_one_tally_however_the_key_is_spelled(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    for quantiles in (
        OUTER,
        {"0.1": -0.02, "0.9": 0.02},
        {"٠.١": -0.02, "٠.٩": 0.02},
    ):
        _settle(store, _record(store, thesis_id, quantiles=quantiles), 100.0, 101.0)
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert set(payload["by_level"]) == {"0.100000-0.900000"}
    assert payload["by_level"]["0.100000-0.900000"]["n"] == 3


def test_a_padded_legacy_key_cannot_add_a_line_to_the_text_report(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    _settle(store, _record(store, thesis_id, quantiles=OUTER), 100.0, 101.0)
    padded = _record(store, thesis_id, quantiles={"0.1\n": -0.02, "0.9": 0.02})
    _settle(store, padded, 100.0, 101.0)
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, ["forecast", "coverage"])
    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[1].startswith("0.100000-0.900000 n=2")


def test_legacy_rows_the_validator_would_refuse_are_skipped(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    duplicate = _record(store, thesis_id, quantiles={"0.1": -0.02, "1e-1": 0.02})
    _settle(store, duplicate, 100.0, 101.0)
    non_monotone = _record(store, thesis_id, quantiles={"0.10": 0.02, "0.90": -0.02})
    _settle(store, non_monotone, 100.0, 101.0)
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rows_examined"] == 2
    assert payload["rows_used"] == 0
    assert payload["by_level"] == {}
    assert {entry["prediction_id"]: entry["reason"] for entry in payload["skipped"]} == {
        duplicate: "duplicate_quantile_level",
        non_monotone: "non_monotone_quantile_value",
    }


def test_each_level_pair_is_counted_on_its_own(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    _five(store, thesis_id)
    wide = _record(store, thesis_id, quantiles={"0.05": -0.03, "0.95": 0.03})
    _settle(store, wide, 100.0, 99.0)
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert set(payload["by_level"]) == {"0.050000-0.950000", "0.100000-0.900000"}
    assert payload["by_level"]["0.100000-0.900000"]["n"] == 5
    assert payload["by_level"]["0.050000-0.950000"]["n"] == 1
    assert payload["by_level"]["0.050000-0.950000"]["hits"] == 1
    assert payload["by_level"]["0.050000-0.950000"]["nominal"] == 0.9


def test_the_report_is_byte_identical_and_order_free(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    _five(store, thesis_id)
    monkeypatch.setenv("JANUS_DB", str(path))

    first = runner.invoke(app, ["forecast", "coverage", "--json"])
    second = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert first.exit_code == 0, first.output
    assert first.output == second.output

    ends = (99.0, 100.0, 101.5, 103.0, 95.0)
    backward, backward_thesis = _seed(tmp_path / "backward.db")
    for end in reversed(ends):
        _settle(backward, _record(backward, backward_thesis, quantiles=OUTER), 100.0, end)
    monkeypatch.setenv("JANUS_DB", str(tmp_path / "backward.db"))
    shuffled = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert shuffled.exit_code == 0, shuffled.output
    assert shuffled.output == first.output


def test_horizon_filter_narrows_the_report(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    _five(store, thesis_id)
    weekly = _record(store, thesis_id, quantiles=OUTER, horizon="1W")
    _settle(store, weekly, 100.0, 101.0)
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, ["forecast", "coverage", "--horizon", "1M", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rows_used"] == 5
    assert set(payload["by_horizon"]) == {"1M"}
    assert payload["by_level"]["0.100000-0.900000"]["n"] == 5

    mixed = runner.invoke(app, ["forecast", "coverage", "--json"])
    mixed_payload = json.loads(mixed.output)
    assert mixed_payload["by_level"]["0.100000-0.900000"]["n"] == 6
    assert mixed_payload["by_horizon"]["1M"]["0.100000-0.900000"]["n"] == 5
    assert mixed_payload["by_horizon"]["1W"]["0.100000-0.900000"]["n"] == 1


def test_as_of_cannot_see_a_forecast_stamped_later(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    _five(store, thesis_id)
    late = _record(store, thesis_id, quantiles=OUTER, as_of=T0 + timedelta(days=60))
    _settle(store, late, 100.0, 101.0, realized_at=T0 + timedelta(days=90))
    monkeypatch.setenv("JANUS_DB", str(path))

    cut = runner.invoke(
        app,
        ["forecast", "coverage", "--as-of", "2026-02-15T00:00:00+00:00", "--json"],
    )
    assert cut.exit_code == 0, cut.output
    payload = json.loads(cut.output)
    assert payload["as_of"] == "2026-02-15T00:00:00+00:00"
    assert payload["rows_examined"] == 5
    assert payload["rows_used"] == 5

    same_instant = runner.invoke(
        app,
        ["forecast", "coverage", "--as-of", "2026-02-15T08:00:00+08:00", "--json"],
    )
    assert json.loads(same_instant.output)["rows_used"] == 5

    whole = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert json.loads(whole.output)["rows_used"] == 6

    # Cut on the run's own stamp, not on settlement: this forecast is in scope.
    after_stamp = runner.invoke(
        app,
        ["forecast", "coverage", "--as-of", "2026-03-05T00:00:00+00:00", "--json"],
    )
    assert after_stamp.exit_code == 0, after_stamp.output
    assert json.loads(after_stamp.output)["rows_used"] == 6

    naive = runner.invoke(
        app, ["forecast", "coverage", "--as-of", "2026-02-15T00:00:00", "--json"]
    )
    assert naive.exit_code == 2
    assert "timezone offset" in _plain(naive.output)


def test_an_empty_ledger_is_a_clean_zero(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("JANUS_DB", str(tmp_path / "empty.db"))

    result = runner.invoke(app, ["forecast", "coverage", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["by_level"] == {}
    assert payload["by_horizon"] == {}
    assert payload["rows_examined"] == 0
    assert payload["rows_used"] == 0
    assert payload["skipped"] == []

    text = runner.invoke(app, ["forecast", "coverage"])
    assert text.exit_code == 0, text.output
    assert "no settled quantile forecasts" in text.output

    bad = runner.invoke(app, ["forecast", "coverage", "--min-n", "0"])
    assert bad.exit_code == 2
    assert "--min-n" in _plain(bad.output)


@pytest.mark.parametrize(
    "quantiles",
    [
        '{"0.5": 0.0}',  # one level is not an interval
        "{}",  # an explicit empty map is a mistake, not an opt-out
        '{"0.10": 0.02, "0.90": 0.02}',  # no width
        '{"0.10": 0.02, "0.90": -0.02}',  # decreasing with the level
        '{"0": -0.02, "1": 0.02}',  # levels outside (0, 1)
        '{"p50": -0.02, "0.90": 0.02}',  # unparseable level key
        '{"0.10\\n": -0.02, "0.90": 0.02}',  # a key carrying a newline
        '{" 0.10 ": -0.02, "0.90": 0.02}',  # a padded key
        '{"0.1": true, "0.9": 2}',  # float(True) would store a 100% return
    ],
)
def test_create_refuses_quantiles_it_cannot_judge(
    tmp_path, monkeypatch, quantiles: str
) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(
        app,
        [
            "forecast",
            "create",
            "--thesis-id",
            thesis_id,
            "--probability",
            "0.6",
            "--model-version",
            "test-v1",
            "--features-hash",
            "abc",
            "--as-of",
            "2026-01-02T00:00:00+00:00",
            "--quantiles",
            quantiles,
            "--json",
        ],
    )
    assert result.exit_code == 2, (quantiles, result.output)
    assert "quantiles" in _plain(result.output)
    assert store.list_predictions() == []


def test_create_and_list_round_trip_the_quantiles(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    monkeypatch.setenv("JANUS_DB", str(path))

    created = runner.invoke(
        app,
        [
            "forecast",
            "create",
            "--thesis-id",
            thesis_id,
            "--probability",
            "0.6",
            "--model-version",
            "test-v1",
            "--features-hash",
            "abc",
            "--as-of",
            "2026-01-02T00:00:00+00:00",
            "--quantiles",
            '{"0.90": 0.02, "0.10": -0.02}',
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output

    listed = runner.invoke(app, ["forecast", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    payload = json.loads(listed.output)
    assert len(payload) == 1
    assert payload[0]["quantiles"] == {"0.90": 0.02, "0.10": -0.02}

    text = runner.invoke(app, ["forecast", "list"])
    assert text.exit_code == 0, text.output
    assert "q=[-0.020000,0.020000]" in text.output

    _record(store, thesis_id)
    plain = runner.invoke(app, ["forecast", "list"])
    assert plain.exit_code == 0, plain.output
    assert "q=[]" in plain.output


def test_list_honours_an_as_of_cut(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    _record(store, thesis_id, quantiles=OUTER, as_of=T0)
    _record(store, thesis_id, quantiles=OUTER, as_of=T0 + timedelta(days=40))
    monkeypatch.setenv("JANUS_DB", str(path))

    cut = runner.invoke(
        app,
        ["forecast", "list", "--as-of", "2026-02-01T00:00:00+00:00", "--json"],
    )
    assert cut.exit_code == 0, cut.output
    assert len(json.loads(cut.output)) == 1

    whole = runner.invoke(app, ["forecast", "list", "--json"])
    assert len(json.loads(whole.output)) == 2

    naive = runner.invoke(app, ["forecast", "list", "--as-of", "2026-02-01T00:00:00"])
    assert naive.exit_code == 2
    assert "timezone offset" in _plain(naive.output)


def test_the_service_refuses_the_same_quantiles_as_the_cli(tmp_path) -> None:
    path = tmp_path / "janus.db"
    store, thesis_id = _seed(path)
    service = JanusService(store)

    with pytest.raises(ValueError, match="quantiles"):
        service.create_forecast(
            thesis_id=thesis_id,
            target="direction",
            horizon="1M",
            as_of="2026-01-02T00:00:00+00:00",
            probability=0.6,
            model_version="test-v1",
            features_hash="abc",
            quantiles={"0.10": 0.02, "0.90": 0.02},
        )
    assert store.list_predictions() == []


def test_mcp_create_exposes_the_quantiles_argument() -> None:
    source = Path("core/janus/mcp/server.py").read_text()
    tree = ast.parse(source)
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "janus_forecast_create"
    )
    arguments = [argument.arg for argument in function.args.args]
    assert "quantiles" in arguments
    defaults = dict(
        zip(arguments[-len(function.args.defaults):], function.args.defaults)
    )
    assert isinstance(defaults["quantiles"], ast.Constant)
    assert defaults["quantiles"].value is None

    call = next(
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "create_forecast"
    )
    assert any(keyword.arg == "quantiles" for keyword in call.keywords)
