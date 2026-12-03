"""Manual recalibration pins one auditable calibrator version (#42).

The card's slice: `janus calibration recalibrate --as-of ...` writes exactly one
version row with its window and sample counts, the same inputs produce the same
digest, changed samples produce a new row instead of mutating the old one, and a
failed write leaves the previous calibrator intact.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.ledger import PredictionLedger
from janus.mcp.auth import AuthorizationError, Authorizer, TokenRegistry
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

AS_OF = datetime(2026, 1, 27, tzinfo=timezone.utc)
BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)
runner = CliRunner()

#: Rich renders CLI errors inside a bordered panel and wraps them at the terminal
#: width, so an 80-column runner can break a flag name across two lines. Asking
#: for a wide, unstyled terminal and reading the message with the layout removed
#: keeps these assertions about the wording rather than about the renderer.
_RUNNER_ENV = {"COLUMNS": "200", "TERM": "dumb", "NO_COLOR": "1"}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _message(result: object) -> str:
    """Return the CLI output with escapes, borders and wrapping removed."""

    text = _ANSI_RE.sub("", result.stdout + result.stderr)  # type: ignore[attr-defined]
    return "".join(text.split()).lower()


def _seed(store: JanusStore, *, count: int = 40, start: int = 0) -> JanusStore:
    """Settle ``count`` predictions at ten-day spacing from ``BASE``."""

    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="...",
        horizon="1M",
        as_of=BASE,
    )
    ledger = PredictionLedger(store)
    for index in range(start, start + count):
        up = index % 2 == 0
        prediction = ledger.record(
            thesis_id=thesis.id,
            target="direction" if up else "up",
            horizon="1M",
            as_of=BASE,
            model_version="logit-v1",
            features_hash="features",
            probability=0.9 if up else 0.1,
        )
        correct = index < start + count - 12
        score = 1.0 if up == correct else 0.0
        ledger.settle(
            prediction.id,
            realized_value={"direction": "up"},
            source="test",
            realized_at=BASE + timedelta(days=10 * index),
            score=score,
        )
    return store


def _rows(db: Path) -> list[dict[str, object]]:
    connection = sqlite3.connect(str(db))
    connection.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM calibration_version ORDER BY as_of, digest"
            )
        ]
    finally:
        connection.close()


def _recalibrate(db: Path, *extra: str):
    return runner.invoke(
        app,
        [
            "calibration",
            "recalibrate",
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
            "--json",
            *extra,
        ],
    )


def test_recalibrate_writes_one_reproducible_version(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db))).close()

    first = _recalibrate(db, "--window-days", "400")
    assert first.exit_code == 0, first.stdout + first.stderr
    payload = json.loads(first.stdout)
    assert payload["status"] == "written"

    rows = _rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["digest"] == payload["digest"]
    assert row["as_of"] == AS_OF.isoformat()
    assert row["window_start"] == (AS_OF - timedelta(days=400)).isoformat()
    assert row["samples"] == payload["samples"] == 40
    assert json.loads(str(row["prediction_ids"])) == payload["prediction_ids"]

    second = _recalibrate(db, "--window-days", "400")
    assert second.exit_code == 0, second.stdout + second.stderr
    assert json.loads(second.stdout)["digest"] == payload["digest"]
    assert json.loads(second.stdout)["status"] == "unchanged"
    # Same inputs: no second row, and no mutation of the first.
    assert _rows(db) == rows


def test_changed_samples_add_a_version_and_leave_the_old_row_alone(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    _seed(store)
    store.close()

    first = _recalibrate(db, "--window-days", "500")
    assert first.exit_code == 0, first.stdout + first.stderr
    first_payload = json.loads(first.stdout)
    before = _rows(db)

    store = JanusStore(str(db))
    _seed(store, count=6, start=40)
    store.close()

    later = AS_OF + timedelta(days=60)
    result = runner.invoke(
        app,
        [
            "calibration",
            "recalibrate",
            "--as-of",
            later.isoformat(),
            "--window-days",
            "500",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    later_payload = json.loads(result.stdout)
    assert later_payload["digest"] != first_payload["digest"]

    rows = _rows(db)
    assert len(rows) == 2
    assert [row["digest"] for row in rows] == [
        before[0]["digest"],
        later_payload["digest"],
    ]
    # The earlier version is byte-for-byte what it was: append-only, no mutation.
    assert rows[0] == before[0]
    assert rows[0]["samples"] == 40
    assert rows[1]["samples"] == 46


def test_below_floor_reports_insufficient_sample_and_writes_nothing(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db)), count=8).close()

    result = runner.invoke(
        app,
        [
            "calibration",
            "recalibrate",
            "--as-of",
            AS_OF.isoformat(),
            "--window-days",
            "400",
            "--min-samples",
            "20",
            "--db",
            str(db),
        ],
    )
    assert result.exit_code == 1
    assert "insufficient_sample" in (result.stdout + result.stderr)
    assert "samples=8" in (result.stdout + result.stderr)
    assert "needs=20" in (result.stdout + result.stderr)
    assert _rows(db) == []


def test_recalibrate_rejects_a_naive_timestamp(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db))).close()

    result = runner.invoke(
        app,
        [
            "calibration",
            "recalibrate",
            "--as-of",
            "2026-01-27T00:00:00",
            "--db",
            str(db),
        ],
    )
    assert result.exit_code == 2
    assert "timezone" in (result.stdout + result.stderr).lower()
    assert _rows(db) == []


def test_a_failed_write_leaves_the_previous_version_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db))).close()

    first = _recalibrate(db, "--window-days", "400")
    assert first.exit_code == 0, first.stdout + first.stderr
    before = _rows(db)
    assert len(before) == 1

    store = JanusStore(str(db))
    _seed(store, count=6, start=40)
    store.close()

    def _explode(self, version):  # noqa: ANN001, ANN202 - test double
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(JanusStore, "insert_calibration_version", _explode)

    result = runner.invoke(
        app,
        [
            "calibration",
            "recalibrate",
            "--as-of",
            (AS_OF + timedelta(days=60)).isoformat(),
            "--window-days",
            "400",
            "--db",
            str(db),
        ],
    )
    assert result.exit_code == 2
    assert "disk I/O error" in (result.stdout + result.stderr)
    # The previous calibrator is still the newest and only row.
    assert _rows(db) == before


def test_a_scoped_service_denies_the_write_and_stores_nothing(
    tmp_path: Path,
) -> None:
    """The write is a tool call, so an authorizer must be able to refuse it.

    The CLI builds the service without an authorizer, so it still writes; a
    service that has one fails closed here and leaves the table untouched.
    """

    db = tmp_path / "janus.db"
    store = JanusStore(str(db))
    _seed(store)
    tokens = TokenRegistry.from_mapping(
        {
            "callers": [
                {"id": "reader", "token": "reader-token", "scopes": ["read"]},
                {"id": "writer", "token": "writer-token", "scopes": ["read", "write"]},
            ]
        }
    )
    service = JanusService(
        store,
        authorizer=Authorizer(
            store,
            tokens=tokens,
            caller_token="reader-token",
            write_approvals_enabled=True,
        ),
    )

    with pytest.raises(AuthorizationError) as excinfo:
        service.recalibrate(AS_OF, window_days=400)
    assert excinfo.value.code == "scope_denied"
    store.close()
    assert _rows(db) == []


def test_non_finite_and_out_of_range_knobs_are_exit_2_not_a_traceback(
    tmp_path: Path,
) -> None:
    """Misconfiguration and thin data must not share an exit status.

    ``half_life_days=inf``/``min_effective=nan`` used to escape as an uncaught
    ``InvalidOnlineSample`` and ``window_days=3_000_000`` as an ``OverflowError``,
    both printing a traceback and exiting 1 — the same status a thin cohort uses.
    """

    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db))).close()

    cases = {
        ("--half-life-days", "inf"): "half-life-days",
        ("--min-effective", "nan"): "min-effective",
        ("--window-days", "3000000"): "window-days",
        ("--window-days", "0"): "window-days",
        ("--min-samples", "0"): "min-samples",
    }
    for (flag, value), needle in cases.items():
        result = runner.invoke(
            app,
            [
                "calibration",
                "recalibrate",
                "--as-of",
                AS_OF.isoformat(),
                "--db",
                str(db),
                flag,
                value,
            ],
            env=_RUNNER_ENV,
        )
        output = _message(result)
        assert result.exit_code == 2, (flag, value, output)
        assert needle in output, (flag, value, output)
        assert "traceback" not in output, (flag, value, output)
        # The refusal is typed by this CLI, not rendered by Typer/Click.
        assert "error[calibration]" in output, (flag, value, output)
    assert _rows(db) == []


def test_a_typed_recalibration_error_exits_2_with_a_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``RecalibrationError`` is a caller mistake, not thin data."""

    from janus.forecast.recalibration import RecalibrationError
    from janus.mcp.service import JanusService

    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db))).close()

    def _explode(self, *args, **kwargs):  # noqa: ANN001, ANN202 - test double
        raise RecalibrationError("duplicate prediction id: p1")

    monkeypatch.setattr(JanusService, "recalibrate", _explode)

    result = runner.invoke(
        app,
        ["calibration", "recalibrate", "--as-of", AS_OF.isoformat(), "--db", str(db)],
    )
    assert result.exit_code == 2
    assert "duplicate prediction id" in (result.stdout + result.stderr)
    assert _rows(db) == []


def test_as_of_that_underflows_the_window_is_exit_2_not_a_traceback(
    tmp_path: Path,
) -> None:
    """A too-early ``as_of`` is a typed refusal, not ``OverflowError``.

    ``window_start = as_of - window_days`` underflows ``datetime.min`` for an
    ``as_of`` in year 1; the CLI must exit 2 with a message and no traceback.
    """

    db = tmp_path / "janus.db"
    _seed(JanusStore(str(db))).close()

    result = runner.invoke(
        app,
        [
            "calibration",
            "recalibrate",
            "--as-of",
            "0001-01-01T00:00:00+00:00",
            "--db",
            str(db),
        ],
    )
    output = (result.stdout + result.stderr).lower()
    assert result.exit_code == 2, output
    assert "traceback" not in output, output
    assert "too early for the window" in output, output
    assert _rows(db) == []


def test_the_library_rejects_an_underflowing_window_with_a_typed_error() -> None:
    from janus.forecast.recalibration import RecalibrationError, build_calibration_version

    with pytest.raises(RecalibrationError, match="too early for the window"):
        build_calibration_version([], as_of=datetime(1, 1, 1, tzinfo=timezone.utc))
