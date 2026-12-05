"""`janus review calibration` names the cut it answered at (#520).

The trust number is the one report a reader is expected to quote, so a
settlement that lands after that reader saw it must not move it. The cut was
already implemented in ``CalibrationService``; this pins the wiring: the flag,
the echoed instant, and the unchanged key set.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.calibration import brier_score
from janus.forecast.ledger import PredictionLedger
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and the rich highlighter
    splits ``--as-of`` into three styled spans, so a raw substring test fails on
    output that is correct."""

    return _ANSI.sub("", text)

runner = CliRunner()
T = datetime(2026, 2, 1, tzinfo=timezone.utc)
DAY = timedelta(days=1)
CUT = T + DAY


def _store(db: Path) -> None:
    """A settled-before-cut prediction and one settled after it."""

    store = JanusStore(str(db))
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME holds its range.",
        horizon="1M",
        as_of=T,
    )
    ledger = PredictionLedger(store)
    before = ledger.record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=T,
        model_version="logit-v1",
        features_hash="features",
        probability=0.8,
    )
    after = ledger.record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=T,
        model_version="logit-v1",
        features_hash="features",
        probability=0.2,
    )
    ledger.settle(
        before.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=T,
        score=1.0,
    )
    ledger.settle(
        after.id,
        realized_value={"direction": "down"},
        source="test",
        realized_at=T + 2 * DAY,
        score=0.0,
    )
    store.close()


def _invoke(db: Path, *extra: str):
    return runner.invoke(
        app, ["review", "calibration", "--db", str(db), *extra]
    )


def test_the_cut_is_deterministic_on_the_json_surface(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _store(db)
    cut = CUT.isoformat()

    first = _invoke(db, "--as-of", cut, "--json")
    second = _invoke(db, "--as-of", cut, "--json")

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert first.stdout == second.stdout
    assert (
        hashlib.sha256(first.stdout.encode()).hexdigest()
        == hashlib.sha256(second.stdout.encode()).hexdigest()
    )


def test_a_later_settlement_does_not_move_the_number(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _store(db)

    cut = _invoke(db, "--as-of", CUT.isoformat(), "--json")
    assert cut.exit_code == 0, cut.output
    payload = json.loads(cut.stdout)
    # Only A counts: probability 0.8 against outcome 1.0. The value is asserted,
    # not just the row count, so a cut that silently dropped both rows fails.
    assert payload["n"] == 1
    assert payload["brier"] == pytest.approx(brier_score([0.8], [1.0]))

    unbounded = _invoke(db, "--json")
    assert unbounded.exit_code == 0, unbounded.output
    assert json.loads(unbounded.stdout)["n"] == 2


def test_the_payload_gains_only_the_cut_key(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _store(db)

    result = _invoke(db, "--as-of", CUT.isoformat(), "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {
        "n",
        "brier",
        "log_loss",
        "ece",
        "reliability",
        "by_regime",
        "by_horizon",
        "by_persona",
        "as_of",
    }
    assert payload["as_of"] == CUT.isoformat().replace("+00:00", "Z")
    assert payload["as_of"].endswith("Z")

    text = _invoke(db, "--as-of", CUT.isoformat())
    assert text.exit_code == 0, text.output
    lines = text.stdout.strip().splitlines()
    assert lines[0].startswith("n=1 brier=")
    assert f"ece={payload['ece']}" in lines[0]
    assert f"log_loss={payload['log_loss']}" in lines[0]
    assert lines[-1] == f"as_of={payload['as_of']}"


def test_the_default_cut_is_the_read_instant_and_is_named(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _store(db)

    result = _invoke(db, "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["n"] == 2
    assert payload["as_of"].endswith("Z")
    # The implied cut is still the whole store, exactly as before the flag.
    assert payload["brier"] is not None

    text = _invoke(db)
    assert text.exit_code == 0, text.output
    assert text.stdout.strip().splitlines()[-1].startswith("as_of=")


def test_bad_input_fails_loudly_without_guessing(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _store(db)

    out_of_range = _invoke(db, "--as-of", "2026-13-01T00:00:00Z", "--json")
    assert out_of_range.exit_code == 2
    assert "--as-of" in _plain(out_of_range.stderr), repr(out_of_range.stderr)

    naive = _invoke(db, "--as-of", "2026-12-05T00:00:00", "--json")
    assert naive.exit_code == 2
    assert "--as-of" in _plain(naive.stderr), repr(naive.stderr)


def test_an_empty_window_is_zero_rows_not_a_perfect_score(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _store(db)

    result = _invoke(db, "--as-of", "1970-01-01T00:00:00Z", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["n"] == 0
    assert payload["brier"] is None
    assert payload["ece"] is None
    assert payload["log_loss"] is None

    text = _invoke(db, "--as-of", "1970-01-01T00:00:00Z")
    assert text.exit_code == 0, text.output
    assert text.stdout.strip().splitlines()[0].startswith("n=0 ")
