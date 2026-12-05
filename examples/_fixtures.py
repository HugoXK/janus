"""One synthetic dataset shared by the three case studies (#61).

The scripts under ``examples/`` must run offline and print the same bytes twice.
Keeping the data here — one entity, one fixed window, one fixed ``as_of`` — is
what makes that true: there is no clock, no environment variable and no file
outside the script's own ``tempfile.TemporaryDirectory()`` in any of them.

This module is imported by the scripts (they put their own directory on
``sys.path``); it is not part of the installed package.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from janus.forecast.ledger import PredictionLedger
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind, Thesis
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

#: The single point-in-time cut every case study uses.
AS_OF = datetime(2026, 1, 5, tzinfo=timezone.utc)
#: The row published after ``AS_OF``; the brief case asserts it never appears.
AFTER_AS_OF_SOURCE = "px-after-as-of"
ENTITY = "ACME"
HORIZON = "1M"
CLOSES = (100.0, 100.8, 101.5, 102.1, 101.2, 101.9)
PROBABILITY = 0.65
#: Six settled rows: four up, two down. Small and mixed on purpose — a
#: constant 0.5 would hide a wrong Brier computation.
SETTLED = (
    (0.65, 1.0),
    (0.55, 1.0),
    (0.80, 1.0),
    (0.40, 0.0),
    (0.70, 1.0),
    (0.30, 0.0),
)


def make_store(path: str) -> JanusStore:
    """An empty store on disk, inside the caller's temporary directory."""

    return JanusStore(path)


def seed_observations(store: JanusStore) -> None:
    """Six price rows before ``AS_OF`` and one after it that must stay invisible."""

    for index, close in enumerate(CLOSES):
        store.insert_observation(
            Observation(
                id=f"px-{index}",
                entity_id=ENTITY,
                kind=ObservationKind.price,
                source="case-study",
                published_at=AS_OF - timedelta(days=30 - index),
                value={"close": close},
                raw_hash=f"px-{index}",
            )
        )
    store.insert_observation(
        Observation(
            id=AFTER_AS_OF_SOURCE,
            entity_id=ENTITY,
            kind=ObservationKind.price,
            source="case-study",
            published_at=AS_OF + timedelta(days=1),
            value={"close": 130.0},
            raw_hash=AFTER_AS_OF_SOURCE,
        )
    )


def seed_thesis(store: JanusStore) -> str:
    """Record one thesis and one forecast; return the prediction id."""

    # Written at the instant it talks about, not at wall-clock now: the brief
    # cut (#509) hides a thesis whose `created_at` is after the brief's `as_of`,
    # because a reader at `AS_OF` could not have written it. A fixture that
    # records a past thesis "today" would therefore be invisible at its own
    # instant — the cut working as specified, not a bug.
    thesis = Thesis(
        id="thesis-acme-1",
        entity_id=ENTITY,
        horizon=HORIZON,
        statement="ACME stays constructive while price holds the recent range.",
        assumptions=["the synthetic series keeps its drift"],
        catalysts=["a synthetic earnings print"],
        risks=["the sample is not a market"],
        falsifiers=["price closes below the 30-day range"],
        as_of=AS_OF,
        created_at=AS_OF,
    )
    store.insert_thesis(thesis)
    prediction = PredictionLedger(store).record(
        thesis_id=thesis.id,
        target="direction",
        horizon=HORIZON,
        as_of=AS_OF,
        model_version="baseline-0.1",
        features_hash="case-study-features",
        probability=PROBABILITY,
    )
    return prediction.id


def settle(store: JanusStore, prediction_id: str, *, score: float = 1.0) -> None:
    """Settle one prediction thirty days after ``AS_OF``."""

    PredictionLedger(store).settle(
        prediction_id,
        realized_value={"direction": "up" if score else "down"},
        source="case-study",
        realized_at=AS_OF + timedelta(days=30),
        score=score,
    )


def seed_settled(store: JanusStore) -> None:
    """Record and settle the fixed six-row set the calibration case study scores."""

    tracker = ThesisTracker(store)
    ledger = PredictionLedger(store)
    for index, (probability, score) in enumerate(SETTLED):
        thesis = tracker.create(
            entity_id=ENTITY,
            statement=f"synthetic case {index}",
            horizon=HORIZON,
            as_of=AS_OF,
            assumptions=["synthetic"],
            catalysts=["synthetic"],
            risks=["synthetic"],
            falsifiers=["synthetic"],
        )
        prediction = ledger.record(
            thesis_id=thesis.id,
            target="direction",
            horizon=HORIZON,
            as_of=AS_OF,
            model_version="baseline-0.1",
            features_hash=f"case-{index}",
            probability=probability,
        )
        settle(store, prediction.id, score=score)


def service(store: JanusStore) -> JanusService:
    return JanusService(store)
