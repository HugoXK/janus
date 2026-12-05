"""The entity brief at a cut shows only what the world had at that instant (#509).

`janus brief <entity> --as-of T` used to cut the observation slice and then add
calibration, theses and forecasts from unbounded reads, so the payload printed
`as_of=T` over content written after it. The fixture below is the same instant
seen three times: before the future row exists, at it, and after the settlement
that a later reader would otherwise be shown early.

Assertions are on membership rather than row order on purpose: the store orders
theses and predictions by `created_at DESC`, which the ledger fills from the wall
clock, and a cut must not depend on that ordering.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.calibration import brier_score
from janus.forecast.ledger import PredictionLedger
from janus.mcp.service import JanusService
from janus.memory.models import Thesis
from janus.memory.store import JanusStore

T = datetime(2026, 3, 10, tzinfo=timezone.utc)
DAY = timedelta(days=1)

runner = CliRunner()


def _thesis(thesis_id: str, *, statement: str, as_of: datetime) -> Thesis:
    return Thesis(
        id=thesis_id,
        entity_id="ACME",
        horizon="1M",
        statement=statement,
        as_of=as_of,
        created_at=as_of,
    )


def _fixture() -> tuple[JanusStore, str, str]:
    """Thesis A and forecast f_A exist at T; B and f_B a day later.

    f_A settles at T-1d and f_B at T+2d, so a cut at T may count one settled
    prediction and a cut at T+1d still may not count two.
    """

    store = JanusStore(":memory:")
    store.insert_thesis(_thesis("thesis-a", statement="A", as_of=T - 2 * DAY))
    store.insert_thesis(_thesis("thesis-b", statement="B", as_of=T + DAY))

    ledger = PredictionLedger(store)
    forecast_a = ledger.record(
        thesis_id="thesis-a",
        target="direction",
        horizon="1M",
        as_of=T - 2 * DAY,
        model_version="logit-v1",
        features_hash="features-a",
        probability=0.9,
    )
    forecast_b = ledger.record(
        thesis_id="thesis-b",
        target="direction",
        horizon="1M",
        as_of=T + DAY,
        model_version="logit-v1",
        features_hash="features-b",
        probability=0.2,
    )
    ledger.settle(
        forecast_a.id,
        realized_value={"direction": "up"},
        source="test",
        realized_at=T - DAY,
        score=1.0,
    )
    ledger.settle(
        forecast_b.id,
        realized_value={"direction": "down"},
        source="test",
        realized_at=T + 2 * DAY,
        score=0.0,
    )
    return store, forecast_a.id, forecast_b.id


def test_brief_at_the_cut_hides_what_was_written_later() -> None:
    store, forecast_a, _ = _fixture()
    payload = JanusService(store).brief("ACME", T)

    assert payload["as_of"] == T.isoformat()
    assert sorted(row["id"] for row in payload["theses"]) == ["thesis-a"]
    assert [row["id"] for row in payload["forecasts"]] == [forecast_a]
    assert payload["calibration"]["n"] == 1
    assert payload["observations"] == []


def test_brief_one_day_later_still_does_not_count_the_later_settlement() -> None:
    store, forecast_a, forecast_b = _fixture()
    payload = JanusService(store).brief("ACME", T + DAY)

    assert sorted(row["id"] for row in payload["theses"]) == ["thesis-a", "thesis-b"]
    assert sorted(row["id"] for row in payload["forecasts"]) == sorted(
        [forecast_a, forecast_b]
    )
    # f_B was written at T+1d but its settlement is at T+2d, so it stays out.
    assert payload["calibration"]["n"] == 1


def test_a_thesis_written_after_the_cut_is_invisible_even_for_an_earlier_as_of() -> None:
    """The write time is part of the promise, not only the ``as_of`` field."""

    store = JanusStore(":memory:")
    store.insert_thesis(
        Thesis(
            id="thesis-early",
            entity_id="ACME",
            horizon="1M",
            statement="written later, dated earlier",
            as_of=T - 2 * DAY,
            created_at=T + DAY,
        )
    )

    cut = JanusService(store).brief("ACME", T)
    assert cut["theses"] == []

    later = JanusService(store).brief("ACME", T + 2 * DAY)
    assert [row["id"] for row in later["theses"]] == ["thesis-early"]


def test_brief_after_both_settlements_reports_the_two_row_brier() -> None:
    store, _, _ = _fixture()
    payload = JanusService(store).brief("ACME", T + 3 * DAY)

    assert payload["calibration"]["n"] == 2
    assert payload["calibration"]["brier"] == pytest.approx(
        brier_score([0.9, 0.2], [1.0, 0.0])
    )


def test_calibrate_without_as_of_keeps_its_unbounded_meaning() -> None:
    store, _, _ = _fixture()
    service = JanusService(store)

    unbounded = service.calibrate()
    assert unbounded["n"] == 2
    assert unbounded["brier"] == pytest.approx(brier_score([0.9, 0.2], [1.0, 0.0]))

    cut = service.calibrate(as_of=T)
    assert cut["n"] == 1
    assert cut["brier"] == pytest.approx(brier_score([0.9], [1.0]))


def test_brief_without_as_of_does_not_narrow_todays_answer() -> None:
    store, _, _ = _fixture()
    payload = JanusService(store).brief("ACME")

    # No cut was asked for: every thesis and every settled prediction, as before.
    assert sorted(row["id"] for row in payload["theses"]) == ["thesis-a", "thesis-b"]
    assert payload["calibration"]["n"] == 2


def test_brief_with_as_of_is_byte_identical_on_a_second_run(tmp_path) -> None:
    path = tmp_path / "janus.db"
    _fixture_store = JanusStore(path)
    _fixture_store.insert_thesis(_thesis("thesis-a", statement="A", as_of=T - 2 * DAY))
    _fixture_store.close()

    env = {"JANUS_DB": str(path)}
    args = ["brief", "ACME", "--as-of", T.isoformat(), "--json"]
    first = runner.invoke(app, args, env=env)
    second = runner.invoke(app, args, env=env)

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert first.output == second.output
    assert json.loads(first.output)["as_of"] == T.isoformat()


def test_brief_with_a_naive_as_of_is_still_refused() -> None:
    result = runner.invoke(app, ["brief", "ACME", "--as-of", "2026-03-10T00:00:00"])

    assert result.exit_code != 0
    assert "as-of" in result.output.lower() or "offset" in result.output.lower()
