"""#509: a brief cut at T must answer with what existed at T — in every section.

The observation slice was already cut; calibration, theses and forecasts were
not, so ``janus brief ACME --as-of T`` printed a stamp and then rewarded
hindsight. These tests pin both directions (content at the instant, absence
after it) and the numbers, not just the presence of a key.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone

from janus.forecast.calibration_service import CalibrationService
from janus.mcp.service import JanusService
from janus.memory.models import Outcome, Prediction, Thesis
from janus.memory.store import JanusStore

T = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


def _store() -> JanusStore:
    """The fixture AC2 describes: one thesis/forecast before T, one after."""

    store = JanusStore(":memory:")
    for thesis_id, when in (("A", T - 2 * DAY), ("B", T + 1 * DAY)):
        store.insert_thesis(
            Thesis(
                id=thesis_id,
                entity_id="ACME",
                horizon="6m",
                statement=f"Margins expand ({thesis_id})",
                created_at=when,
                as_of=when,
            )
        )
    for prediction_id, thesis_id, when in (
        ("f_A", "A", T - 2 * DAY),
        ("f_B", "B", T + 1 * DAY),
    ):
        store.insert_prediction(
            Prediction(
                id=prediction_id,
                thesis_id=thesis_id,
                target="ACME revenue",
                horizon="6m",
                probability=0.7,
                model_version="test",
                features_hash="hash",
                created_at=when,
                as_of=when,
            )
        )
    for outcome_id, prediction_id, when, score in (
        ("o_A", "f_A", T - 1 * DAY, 1.0),
        ("o_B", "f_B", T + 2 * DAY, 0.0),
    ):
        store.insert_outcome(
            Outcome(
                id=outcome_id,
                prediction_id=prediction_id,
                realized_value={"direction": "up"},
                realized_at=when,
                source="test",
                # A settled outcome with no score is skipped by the calibration
                # service, so the fixture has to carry the score it means.
                score=score,
            )
        )
        store.attach_outcome(prediction_id, outcome_id)
    return store


def _ids(rows: list[dict]) -> list[str]:
    return [row["id"] for row in rows]


def test_a_brief_at_t_shows_only_what_existed_at_t() -> None:
    """AC1 + AC2(a): post-T thesis, forecast and settlement are all absent."""

    service = JanusService(_store())

    payload = service.brief("ACME", T)

    assert _ids(payload["theses"]) == ["A"]
    assert _ids(payload["forecasts"]) == ["f_A"]
    assert payload["calibration"]["n"] == 1


def test_a_brief_just_after_t_admits_the_thesis_but_not_the_settlement() -> None:
    """AC2(b): the row becomes visible at T+1d while its outcome is still future."""

    service = JanusService(_store())

    payload = service.brief("ACME", T + DAY)

    # The brief keeps the store's own order (created_at DESC); the cut is a
    # membership question, so the assertion is order-insensitive here too.
    assert sorted(_ids(payload["theses"])) == ["A", "B"]
    # Forecast order stays the store's (created_at DESC), which is not the id
    # order; the cut is asserted on membership, the order contract is untouched.
    assert sorted(_ids(payload["forecasts"])) == ["f_A", "f_B"]
    assert payload["calibration"]["n"] == 1


def test_a_brief_after_every_settlement_counts_both_outcomes() -> None:
    """AC2(c): the numbers, computed independently from the same fixture."""

    store = _store()
    service = JanusService(store)

    payload = service.brief("ACME", T + 3 * DAY)

    # The brief keeps the store's own order (created_at DESC); the cut is a
    # membership question, so the assertion is order-insensitive here too.
    assert sorted(_ids(payload["theses"])) == ["A", "B"]
    assert sorted(_ids(payload["forecasts"])) == ["f_A", "f_B"]
    assert payload["calibration"]["n"] == 2
    assert payload["calibration"]["brier"] == asdict(
        CalibrationService.from_store(store, as_of=T + 3 * DAY)
    )["brier"]


def test_the_unbounded_calibration_keeps_every_settlement() -> None:
    """AC3: ``janus calibrate`` reports the same totals as before the change."""

    service = JanusService(_store())

    assert service.calibrate()["n"] == 2
    assert service.list_theses() and len(service.list_theses()) == 2


def test_a_thesis_written_before_t_about_a_later_instant_is_not_visible() -> None:
    """The ``as_of`` bound matters on its own: back-dating is not a way in."""

    store = JanusStore(":memory:")
    store.insert_thesis(
        Thesis(
            id="backdated",
            entity_id="ACME",
            horizon="6m",
            statement="Written early about a later instant",
            created_at=T - 2 * DAY,
            as_of=T + 5 * DAY,
        )
    )
    service = JanusService(store)

    assert _ids(service.brief("ACME", T)["theses"]) == []
    assert _ids(service.brief("ACME", T + 6 * DAY)["theses"]) == ["backdated"]


def test_a_thesis_written_after_t_about_an_earlier_instant_is_not_visible() -> None:
    """The ``created_at`` bound matters on its own: lookahead is not a way in."""

    store = JanusStore(":memory:")
    store.insert_thesis(
        Thesis(
            id="lookahead",
            entity_id="ACME",
            horizon="6m",
            statement="Hindsight posing as a past view",
            created_at=T + 5 * DAY,
            as_of=T - 5 * DAY,
        )
    )
    service = JanusService(store)

    assert _ids(service.brief("ACME", T)["theses"]) == []
    assert _ids(service.brief("ACME", T + 6 * DAY)["theses"]) == ["lookahead"]


def test_two_briefs_at_the_same_instant_are_identical() -> None:
    """AC4: the cut is a function of the store and the instant, nothing else."""

    service = JanusService(_store())

    first = service.brief("ACME", T)
    second = service.brief("ACME", T)

    assert first == second
    assert first["as_of"] == T.isoformat()


def test_an_entity_with_no_observations_still_cuts_the_other_sections() -> None:
    """An empty observation slice must not silently re-open the other three."""

    service = JanusService(_store())

    payload = service.brief("NOTHING", T)

    assert payload["observations"] == []
    assert _ids(payload["theses"]) == ["A"]
    assert _ids(payload["forecasts"]) == ["f_A"]
    assert payload["calibration"]["n"] == 1
