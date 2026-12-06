"""Temporal-leakage suite tests (#137).

The suite is only meaningful if it fails on a guard that leaks. Every test
therefore pins both sides: the reference guard passes, and the shipped
deliberately broken guard reports leaks.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.leakage import (
    LEAKAGE_SUITE_VERSION,
    InvalidTemporalRow,
    LeakageViolation,
    TemporalConflict,
    TemporalRow,
    fuzz_temporal_guard,
    leaky_guard,
    load_temporal_rows,
    published_guard,
)
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
AS_OF = BASE + timedelta(hours=3)
runner = CliRunner()


def _rows() -> list[TemporalRow]:
    return [
        TemporalRow("r1", "macro", BASE, {"value": 1}),
        TemporalRow("r2", "macro", BASE + timedelta(hours=1), {"value": 2}),
        TemporalRow("r3", "prices", BASE + timedelta(hours=2), {"value": 3}),
    ]


def _write_fixture(path: Path, rows: list[TemporalRow]) -> Path:
    payload = {"rows": [row.to_dict() for row in rows]}
    path.write_text(json.dumps(payload))
    return path


def test_published_guard_is_sorted_and_excludes_future_rows() -> None:
    rows = _rows() + [TemporalRow("future", "macro", AS_OF + timedelta(seconds=1), {"v": 4})]

    visible = published_guard(rows, AS_OF)

    assert [row.row_id for row in visible] == ["r1", "r2", "r3"]
    assert published_guard(list(reversed(rows)), AS_OF) == visible


def test_published_guard_accepts_an_identical_duplicate_and_rejects_a_conflict() -> None:
    rows = _rows()
    duplicate = TemporalRow("r1", "macro", BASE, {"value": 1})
    assert published_guard(rows + [duplicate], AS_OF) == published_guard(rows, AS_OF)

    conflict = TemporalRow("r9", "macro", BASE, {"value": 99})
    with pytest.raises(TemporalConflict, match="conflicting duplicate for macro"):
        published_guard(rows + [conflict], AS_OF)


def test_published_guard_rejects_a_row_id_reused_with_a_different_value() -> None:
    rows = _rows() + [TemporalRow("r1", "macro", BASE, {"value": 99})]

    with pytest.raises(TemporalConflict, match="row id r1 repeats"):
        published_guard(rows, AS_OF)


def test_reference_guard_survives_every_attack() -> None:
    report = fuzz_temporal_guard(_rows(), as_of=AS_OF)

    assert report.ok is True
    assert report.version == LEAKAGE_SUITE_VERSION
    assert report.rows == 3
    assert [attack.attack for attack in report.attacks] == [
        "future-row",
        "restatement",
        "restatement-forward",
        "duplicate-identical",
        "duplicate-conflict",
        "shuffled-time",
    ]
    assert all(attack.passed for attack in report.attacks)
    assert report.leaked == ()
    assert len(report.digest) == 64
    assert json.dumps(report.to_dict(), allow_nan=False)


def test_leaky_guard_fails_loudly_and_names_the_leaks() -> None:
    report = fuzz_temporal_guard(_rows(), as_of=AS_OF, guard=leaky_guard)

    failed = {attack.attack for attack in report.attacks if not attack.passed}
    assert report.ok is False
    assert {"future-row", "restatement", "duplicate-conflict"} <= failed
    assert "attack-future-1d" in report.leaked
    assert "attack-restatement" in report.leaked

    with pytest.raises(LeakageViolation, match="future-row"):
        report.raise_for_leaks()


def test_report_digest_is_independent_of_input_order() -> None:
    first = fuzz_temporal_guard(_rows(), as_of=AS_OF, seed=7)
    second = fuzz_temporal_guard(list(reversed(_rows())), as_of=AS_OF, seed=7)

    assert first.digest == second.digest
    assert first.to_dict() == second.to_dict()


def test_empty_or_malformed_input_is_a_typed_error() -> None:
    with pytest.raises(InvalidTemporalRow, match="no rows"):
        fuzz_temporal_guard([], as_of=AS_OF)
    with pytest.raises(InvalidTemporalRow, match="timezone-aware"):
        TemporalRow("x", "k", datetime(2026, 1, 1), 1)
    with pytest.raises(InvalidTemporalRow, match="row_id"):
        TemporalRow("", "k", BASE, 1)
    with pytest.raises(InvalidTemporalRow, match="key"):
        TemporalRow("x", "", BASE, 1)
    with pytest.raises(InvalidTemporalRow, match="strict JSON"):
        TemporalRow("x", "k", BASE, float("nan"))


def test_fixture_loader_validates_fields_and_timestamps(tmp_path: Path) -> None:
    path = _write_fixture(tmp_path / "clean.json", _rows())
    loaded = load_temporal_rows(path)
    assert [row.row_id for row in loaded] == ["r1", "r2", "r3"]

    with pytest.raises(InvalidTemporalRow, match="unknown fields"):
        bad = tmp_path / "unknown.json"
        bad.write_text(json.dumps({"rows": [{"row_id": "a", "key": "k", "published_at": BASE.isoformat(), "value": 1, "extra": 2}]}))
        load_temporal_rows(bad)

    with pytest.raises(InvalidTemporalRow, match="not ISO-8601"):
        bad = tmp_path / "badtime.json"
        bad.write_text(json.dumps({"rows": [{"row_id": "a", "key": "k", "published_at": "yesterday", "value": 1}]}))
        load_temporal_rows(bad)

    with pytest.raises(InvalidTemporalRow, match="missing"):
        bad = tmp_path / "missing.json"
        bad.write_text(json.dumps({"rows": [{"row_id": "a", "key": "k", "published_at": BASE.isoformat()}]}))
        load_temporal_rows(bad)

    with pytest.raises(InvalidTemporalRow, match="no rows"):
        bad = tmp_path / "empty.json"
        bad.write_text(json.dumps({"rows": []}))
        load_temporal_rows(bad)

    with pytest.raises(InvalidTemporalRow, match="fixture not found"):
        load_temporal_rows(tmp_path / "nope.json")

    with pytest.raises(InvalidTemporalRow, match="invalid JSON"):
        bad = tmp_path / "broken.json"
        bad.write_text("{")
        load_temporal_rows(bad)


def test_cli_json_and_text_report_the_suite(tmp_path: Path) -> None:
    fixture = _write_fixture(tmp_path / "clean.json", _rows())

    json_result = runner.invoke(
        app,
        ["eval", "leakage", "--fixture", str(fixture), "--as-of", AS_OF.isoformat(), "--json"],
    )
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.stdout)
    assert payload["ok"] is True
    assert len(payload["attacks"]) == 6

    text_result = runner.invoke(
        app,
        ["eval", "leakage", "--fixture", str(fixture), "--as-of", AS_OF.isoformat()],
    )
    assert text_result.exit_code == 0, text_result.output
    assert "future-row: ok" in text_result.output
    assert "ok=true" in text_result.output


def test_cli_leaked_negative_control_exits_one(tmp_path: Path) -> None:
    fixture = _write_fixture(tmp_path / "clean.json", _rows())

    result = runner.invoke(
        app,
        [
            "eval",
            "leakage",
            "--fixture",
            str(fixture),
            "--as-of",
            AS_OF.isoformat(),
            "--leaked",
        ],
    )

    assert result.exit_code == 1
    assert "LEAK" in result.output
    assert "guard failed the suite" in result.output


def test_cli_naive_as_of_is_rejected_before_reading_the_fixture(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "eval",
            "leakage",
            "--fixture",
            str(tmp_path / "missing.json"),
            "--as-of",
            "2026-01-01T03:00:00",
        ],
    )

    assert result.exit_code != 0
    assert "must include a timezone offset" in result.output


def test_committed_fixture_is_synthetic_and_clean() -> None:
    fixture = Path("tests/fixtures/leakage-clean.json")
    rows = load_temporal_rows(fixture)

    assert rows
    assert all(row.row_id.startswith("syn-") for row in rows)
    assert all(row.value.get("synthetic") is True for row in rows)
    report = fuzz_temporal_guard(rows, as_of=AS_OF)
    assert report.ok is True


def _inline_rows() -> list[dict[str, object]]:
    return [
        {
            "row_id": "r1",
            "key": "macro",
            "published_at": BASE.isoformat(),
            "value": {"value": 1},
        },
        {
            "row_id": "r2",
            "key": "macro",
            "published_at": (BASE + timedelta(hours=1)).isoformat(),
            "value": {"value": 2},
        },
    ]


def test_service_runs_the_suite_and_keeps_the_negative_control() -> None:
    service = JanusService(JanusStore(":memory:"))

    clean = service.leakage_fuzz(_inline_rows(), AS_OF)
    assert clean["ok"] is True
    assert clean["rows"] == 2

    leaked = service.leakage_fuzz(_inline_rows(), AS_OF, leaked=True)
    assert leaked["ok"] is False
    assert any(not attack["passed"] for attack in leaked["attacks"])


def _narrowing_guard(rows, as_of) -> tuple[TemporalRow, ...]:
    """A validity-window guard: the visible rows minus one entity."""

    return tuple(
        row for row in published_guard(rows, as_of) if row.row_id != "r2"
    )


def _issue_fixture() -> list[TemporalRow]:
    """The #627 fixture: r3 is published after as_of, r2 is narrowed out."""

    return [
        TemporalRow("r1", "k", datetime(2026, 1, 1, tzinfo=timezone.utc), 1),
        TemporalRow("r2", "k", datetime(2026, 1, 2, tzinfo=timezone.utc), 2),
        TemporalRow("r3", "k", datetime(2026, 1, 20, tzinfo=timezone.utc), 3),
    ]


def test_a_narrowing_guard_is_not_reported_as_a_leak() -> None:
    report = fuzz_temporal_guard(
        _issue_fixture(),
        as_of=datetime(2026, 1, 10, tzinfo=timezone.utc),
        guard=_narrowing_guard,
    )

    assert report.ok is True, [
        (attack.attack, attack.detail) for attack in report.attacks if not attack.passed
    ]
    assert report.leaked == ()


def test_a_guard_that_adds_a_future_row_still_fails() -> None:
    stamp = datetime(2026, 1, 10, tzinfo=timezone.utc)
    future = TemporalRow(
        "attack-future-in-base", "k", stamp + timedelta(seconds=1), {"leak": True}
    )

    def future_guard(rows, as_of) -> tuple[TemporalRow, ...]:
        return tuple(published_guard(rows, as_of)) + (future,)

    report = fuzz_temporal_guard(_issue_fixture(), as_of=stamp, guard=future_guard)

    assert report.ok is False
    future_attack = next(
        attack for attack in report.attacks if attack.attack == "future-row"
    )
    assert future_attack.passed is False
    assert future.row_id in report.leaked


def test_a_row_published_exactly_at_as_of_is_not_a_future_row() -> None:
    """The boundary itself: ``published_at == as_of`` is visible, not a leak.

    The contract is ``published_at <= as_of``, so a guard that returns a row
    stamped exactly at the cut is correct; only a strictly later stamp is a
    ``future-row`` leak (#644). The reference guard is fed such a row here, and
    the assertion above the report keeps the test honest: if ``published_guard``
    ever dropped the boundary row, the report would still pass and this test
    would stop pinning the comparison in ``fuzz_temporal_guard``.
    """

    stamp = datetime(2026, 1, 10, tzinfo=timezone.utc)
    exactly = TemporalRow("r-at-as-of", "k", stamp, {"value": 1})
    rows = [
        TemporalRow("r-earlier", "k", stamp - timedelta(days=1), {"value": 0}),
        exactly,
    ]

    visible = published_guard(rows, stamp)
    assert [row.row_id for row in visible] == ["r-earlier", "r-at-as-of"]

    report = fuzz_temporal_guard(rows, as_of=stamp)

    assert report.ok is True, [
        (attack.attack, attack.detail) for attack in report.attacks if not attack.passed
    ]
    future = next(attack for attack in report.attacks if attack.attack == "future-row")
    assert future.passed is True
    assert exactly.row_id not in report.leaked
    assert report.leaked == ()
