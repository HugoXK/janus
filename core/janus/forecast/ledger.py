from __future__ import annotations

from datetime import datetime
from typing import Optional
from uuid import uuid4

from ..logging import correlation_stamp, inherit_correlation
from ..memory.audit import AuditChain, outcome_payload, prediction_payload
from ..memory.models import Outcome, Prediction, utcnow
from ..memory.store import JanusStore
from ..telemetry import span


class PredictionLedger:
    """Append-only prediction ledger.

    The whole point is that a forecast is recorded *before* the outcome is
    known. There is no update path for the forecast itself; only an outcome can
    be attached later. Every write is also appended to the tamper-evident audit
    chain.
    """

    def __init__(self, store: JanusStore) -> None:
        self.store = store
        self.audit = AuditChain(store)

    def record(
        self,
        *,
        thesis_id: str,
        target: str,
        horizon: str,
        as_of: datetime,
        model_version: str,
        features_hash: str,
        probability: Optional[float] = None,
        quantiles: Optional[dict[str, float]] = None,
    ) -> Prediction:
        """Record one forecast as a ``forecast`` span, then write it."""

        thesis = self.store.get_thesis(thesis_id)
        # A ledger call from a CLI entry point arrives with no correlation
        # scope, so this entry point fills the missing provenance itself; an
        # outer scope (the demo's) keeps its own run_id.
        with inherit_correlation(
            run_id=uuid4().hex,
            entity_id=thesis.entity_id if thesis is not None else None,
            as_of=correlation_stamp(as_of),
        ), span("forecast", as_of=as_of, target=target, horizon=horizon):
            return self._record(
                thesis_id=thesis_id,
                target=target,
                horizon=horizon,
                as_of=as_of,
                model_version=model_version,
                features_hash=features_hash,
                probability=probability,
                quantiles=quantiles,
            )

    def _record(
        self,
        *,
        thesis_id: str,
        target: str,
        horizon: str,
        as_of: datetime,
        model_version: str,
        features_hash: str,
        probability: Optional[float] = None,
        quantiles: Optional[dict[str, float]] = None,
    ) -> Prediction:
        if probability is not None and not 0.0 <= probability <= 1.0:
            raise ValueError("probability must be in [0, 1]")
        if as_of > utcnow():
            raise ValueError("as_of cannot be in the future")

        prediction = Prediction(
            id=uuid4().hex,
            thesis_id=thesis_id,
            target=target,
            horizon=horizon,
            probability=probability,
            quantiles=quantiles or {},
            model_version=model_version,
            features_hash=features_hash,
            as_of=as_of,
        )
        # One transaction: a failed audit append must not leave a durable,
        # never-chained prediction behind.
        with self.store.locked():
            try:
                self.store.insert_prediction(prediction, commit=False)
                self.audit.append(
                    "prediction",
                    prediction.id,
                    prediction_payload(prediction),
                    recorded_at=prediction.created_at,
                    commit=False,
                )
                self.store.connection.commit()
            except BaseException:
                self.store.connection.rollback()
                raise
        return prediction

    def settle(
        self,
        prediction_id: str,
        *,
        realized_value: dict,
        source: str,
        realized_at: datetime,
        score: Optional[float] = None,
    ) -> Outcome:
        prediction = self.store.get_prediction(prediction_id)
        if prediction is None:
            raise KeyError(f"unknown prediction: {prediction_id}")
        if prediction.outcome_id is not None:
            raise ValueError(f"prediction already settled: {prediction_id}")

        outcome = Outcome(
            id=uuid4().hex,
            prediction_id=prediction_id,
            realized_value=realized_value,
            realized_at=realized_at,
            source=source,
            score=score,
        )
        with self.store.locked():
            try:
                self.store.insert_outcome(outcome, commit=False)
                self.store.attach_outcome(prediction_id, outcome.id, commit=False)
                self.audit.append(
                    "outcome", outcome.id, outcome_payload(outcome), commit=False
                )
                self.store.connection.commit()
            except BaseException:
                self.store.connection.rollback()
                raise
        return outcome

    def open_predictions(self) -> list[Prediction]:
        return self.store.list_predictions(open_only=True)
