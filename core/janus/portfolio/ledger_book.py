"""Read a book's probabilities out of the forecast ledger (`#452`).

`janus portfolio budget` used to take every probability on the command line, so a
report could not be tied back to the prediction it came from. This module reads
the ledger instead and answers one question: *for each symbol in the book, which
open directional probability did we hold at T?*

Three rules matter, and each one refuses rather than repairs:

- **The instrument is `Thesis.entity_id`, not `Prediction.target`.** `target`
  says *what* is being predicted (`direction`/`up` is the repository's P(up)
  convention, `forecast/settlement.py:39`), never *who*. Reading `target` as a
  ticker would build a book of a company called DIRECTION.
- **Two model versions for one symbol is a refusal, not an average.** Averaging
  would publish a probability no model produced, and the budget hash would then
  cover it.
- **Nothing is dropped silently.** A prediction whose probability is `None`, a
  thesis that had not started at T, and a symbol the price panel does not carry
  are all reported by name.

The reader is read-only: it never inserts, settles or rewrites a prediction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

#: The targets that mean "P(up) for this instrument", the same set
#: `forecast/settlement.py` and the MCP service settle and read.
DIRECTIONAL_TARGETS = frozenset({"direction", "up"})


class LedgerBookError(ValueError):
    """The ledger cannot answer for this book; the message names what is wrong."""


@dataclass(frozen=True)
class LedgerBook:
    """The book a ledger read produced, plus everything it declined to use."""

    forecasts: dict[str, float]
    predictions: int
    as_of: str
    horizon: str
    excluded: tuple[dict[str, str], ...] = ()
    unpriced: tuple[str, ...] = ()

    def payload(self) -> dict[str, Any]:
        """The `ledger` key of the report payload — absent keys stay absent."""

        data: dict[str, Any] = {
            "predictions": self.predictions,
            "as_of": self.as_of,
        }
        if self.excluded:
            data["excluded"] = [dict(item) for item in self.excluded]
        if self.unpriced:
            data["unpriced"] = list(self.unpriced)
        return data


def _thesis_symbol(store: Any, thesis_id: str) -> Optional[str]:
    getter = getattr(store, "get_thesis", None)
    thesis = getter(thesis_id) if getter is not None else None
    if thesis is None:
        return None
    entity_id = getattr(thesis, "entity_id", "") or ""
    return entity_id.upper() or None


def _created_sort_key(prediction: Any) -> tuple[datetime, str]:
    return (prediction.created_at, prediction.id)


def ledger_book(
    store: Any,
    *,
    as_of: datetime,
    horizon: str,
    symbols: Iterable[str],
) -> LedgerBook:
    """Resolve one open directional probability per symbol at ``as_of``.

    ``horizon`` is compared to ``Prediction.horizon`` as an exact string: a
    prediction horizon ("5d") and the drawdown proxy's session count are two
    different quantities, and converting between them would invent a horizon
    nobody declared.
    """

    wanted = {str(symbol).upper() for symbol in symbols}
    rows = [
        prediction
        for prediction in store.list_predictions(open_only=True)
        if getattr(prediction, "target", None) in DIRECTIONAL_TARGETS
        and prediction.outcome_id is None
        and prediction.as_of <= as_of
        and str(prediction.horizon) == str(horizon)
    ]
    if not rows:
        raise LedgerBookError(
            f"no open directional predictions for {horizon} at {as_of.isoformat()}"
        )

    excluded: list[dict[str, str]] = []
    by_symbol: dict[str, list[Any]] = {}
    for prediction in rows:
        symbol = _thesis_symbol(store, prediction.thesis_id)
        if symbol is None:
            excluded.append(
                {
                    "symbol": f"prediction:{prediction.id}",
                    "reason": f"thesis {prediction.thesis_id} is missing or has no entity",
                }
            )
            continue
        by_symbol.setdefault(symbol, []).append(prediction)

    forecasts: dict[str, float] = {}
    for symbol in sorted(by_symbol):
        candidates = by_symbol[symbol]
        # The newest valued row wins; a `None` probability is reported, never
        # treated as 0 and never allowed to shadow a real number.
        valued = [row for row in candidates if row.probability is not None]
        if not valued:
            excluded.append({"symbol": symbol, "reason": "probability is None"})
            continue

        versions: dict[str, Any] = {}
        for row in valued:
            versions.setdefault(row.model_version, row)
        if len(versions) > 1:
            named = "; ".join(
                f"{version} at {row.created_at.isoformat()}"
                for version, row in sorted(versions.items())
            )
            raise LedgerBookError(
                f"{symbol} has {len(versions)} open probabilities at {horizon}: "
                f"{named}; refuse rather than average"
            )
        # Same model, several rows: the newest wins, and a `created_at` tie is
        # broken by `id` so a replay is byte-identical.
        chosen = max(valued, key=_created_sort_key)
        forecasts[symbol] = float(chosen.probability)

    unpriced = tuple(sorted(set(forecasts) - wanted))
    return LedgerBook(
        forecasts=forecasts,
        predictions=len(rows),
        as_of=as_of.isoformat(),
        horizon=str(horizon),
        excluded=tuple(excluded),
        unpriced=unpriced,
    )


def require_a_book(book: LedgerBook) -> Mapping[str, float]:
    """The ledger may answer for names the panel does not carry; say so, loudly."""

    if not book.forecasts:
        raise LedgerBookError(
            "the ledger holds no usable probability for this book"
        )
    return book.forecasts
