"""Point-in-time FX rates, stored as published facts rather than forecasts.

A rate answers one question: at ``as_of``, how many units of ``quote`` did one
unit of ``base`` buy *according to a publication available at that instant*?
The store keeps the publication instant in the same column it reads, so a later
rate never fills an earlier cut.

Only a direct row or the inverse of the opposite pair is returned. That is
deliberate: an inverse is exact arithmetic on the same observation, while a
triangular cross is a derived number the record did not publish. A missing pair
is a typed ``fx_rate_missing`` naming the pair and the cut, never a silent 1.0.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Union

from ..memory.models import utcnow
from ..memory.store import JanusStore

CURRENCY_RULE = re.compile(r"^[A-Z]{3}$")
DEFAULT_HISTORY_LIMIT = 100
MAX_HISTORY_LIMIT = 1000


class FxError(Exception):
    """Base class for FX failures."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


def _code(value: Any, label: str) -> str:
    if not isinstance(value, str) or not CURRENCY_RULE.fullmatch(value):
        raise FxError(
            "fx_code_invalid",
            f"{label} {value!r} is not a three-letter uppercase currency code",
        )
    return value


def _cut(value: Union[str, datetime], label: str = "as_of") -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str) and value.strip():
        try:
            stamp = datetime.fromisoformat(value.strip())
        except ValueError:
            raise FxError(
                "fx_timestamp_invalid",
                f"{label} {value!r} is not an ISO timestamp",
            ) from None
    else:
        raise FxError(
            "fx_timestamp_invalid",
            f"{label} must be an ISO timestamp or a datetime, got {value!r}",
        )
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise FxError(
            "fx_timestamp_invalid",
            f"{label} {value!r} has no offset; an FX cut must be unambiguous",
        )
    return stamp.astimezone(timezone.utc)


def _rate_value(value: Any) -> float:
    try:
        rate = float(value)
    except (TypeError, ValueError):
        raise FxError("fx_rate_invalid", f"rate {value!r} is not a number") from None
    if not math.isfinite(rate) or rate <= 0.0:
        raise FxError(
            "fx_rate_invalid",
            f"rate {value!r} must be a positive finite number",
        )
    return rate


@dataclass(frozen=True)
class FxRate:
    """One published rate, normalized to UTC."""

    base: str
    quote: str
    as_of: datetime
    rate: float
    source: str
    raw_hash: str
    recorded_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "base": self.base,
            "quote": self.quote,
            "as_of": self.as_of.isoformat(),
            "rate": self.rate,
            "source": self.source,
            "raw_hash": self.raw_hash,
            "recorded_at": self.recorded_at.isoformat(),
        }


class FxRateStore:
    """Record and resolve point-in-time FX rates on an existing store."""

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    @staticmethod
    def _digest(base: str, quote: str, as_of: datetime, rate: float) -> str:
        body = json.dumps(
            {
                "base": base,
                "quote": quote,
                "as_of": as_of.isoformat(),
                "rate": rate,
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    @staticmethod
    def _row(row: Any) -> FxRate:
        return FxRate(
            base=str(row["base"]),
            quote=str(row["quote"]),
            as_of=datetime.fromisoformat(str(row["as_of"])).astimezone(timezone.utc),
            rate=float(row["rate"]),
            source=str(row["source"]),
            raw_hash=str(row["raw_hash"]),
            recorded_at=datetime.fromisoformat(str(row["recorded_at"])).astimezone(
                timezone.utc
            ),
        )

    def record(
        self,
        base: Any,
        quote: Any,
        as_of: Union[str, datetime],
        rate: Any,
        *,
        source: str = "manual",
        raw_hash: Optional[str] = None,
        recorded_at: Optional[datetime] = None,
    ) -> FxRate:
        """Store one observation; the same row is idempotent, a conflict is not.

        A different rate for the same pair and instant is refused rather than
        overwritten: history is evidence, and an operator who mistyped a rate
        records a corrected publication at a new instant instead of rewriting
        the old one.
        """

        base = _code(base, "base")
        quote = _code(quote, "quote")
        if base == quote:
            raise FxError(
                "fx_pair_invalid",
                f"base and quote are both {base}; a pair needs two currencies",
            )
        cut = _cut(as_of)
        value = _rate_value(rate)
        if not isinstance(source, str) or not source.strip():
            raise FxError("fx_source_invalid", "source must be a non-empty string")
        digest = raw_hash or self._digest(base, quote, cut, value)
        if not isinstance(digest, str) or len(digest) != 64:
            raise FxError("fx_source_invalid", "raw_hash must be 64 hex characters")
        stamp = recorded_at or utcnow()
        if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
            raise FxError("fx_timestamp_invalid", "recorded_at must carry an offset")
        stamp = stamp.astimezone(timezone.utc)

        with self.store.locked():
            connection = self.store.connection
            existing = connection.execute(
                "SELECT * FROM fx_rate WHERE base = ? AND quote = ? AND as_of = ?",
                (base, quote, cut.isoformat()),
            ).fetchone()
            if existing is not None:
                current = self._row(existing)
                if current.rate != value:
                    raise FxError(
                        "fx_rate_conflict",
                        f"{base}/{quote} at {cut.isoformat()} already carries "
                        f"{current.rate!r}, not {value!r}",
                    )
                return current
            connection.execute(
                """
                INSERT INTO fx_rate
                    (base, quote, as_of, rate, source, raw_hash, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    base,
                    quote,
                    cut.isoformat(),
                    value,
                    source.strip(),
                    digest,
                    stamp.isoformat(),
                ),
            )
            connection.commit()
        return FxRate(
            base=base,
            quote=quote,
            as_of=cut,
            rate=value,
            source=source.strip(),
            raw_hash=digest,
            recorded_at=stamp,
        )

    def _latest(self, base: str, quote: str, cut: datetime) -> Optional[dict[str, Any]]:
        row = self.store.connection.execute(
            """
            SELECT * FROM fx_rate
            WHERE base = ? AND quote = ? AND as_of <= ?
            ORDER BY as_of DESC
            LIMIT 1
            """,
            (base, quote, cut.isoformat()),
        ).fetchone()
        return None if row is None else dict(row)

    def rate(
        self, base: Any, quote: Any, as_of: Union[str, datetime]
    ) -> tuple[FxRate, str]:
        """``(rate, "direct" | "inverse")`` for the latest publication at the cut."""

        base = _code(base, "base")
        quote = _code(quote, "quote")
        if base == quote:
            raise FxError(
                "fx_pair_invalid",
                f"base and quote are both {base}; request a real pair",
            )
        cut = _cut(as_of)
        with self.store.locked():
            direct = self._latest(base, quote, cut)
            if direct is not None:
                return self._row(direct), "direct"
            opposite = self._latest(quote, base, cut)
        if opposite is None:
            raise FxError(
                "fx_rate_missing",
                f"no {base}/{quote} rate at or before {cut.isoformat()}",
            )
        inverse = self._row(opposite)
        return (
            FxRate(
                base=base,
                quote=quote,
                as_of=inverse.as_of,
                rate=1.0 / inverse.rate,
                source=inverse.source,
                raw_hash=inverse.raw_hash,
                recorded_at=inverse.recorded_at,
            ),
            "inverse",
        )

    def convert(
        self, amount: Any, base: Any, quote: Any, as_of: Union[str, datetime]
    ) -> dict[str, Any]:
        """Convert ``amount`` at the rate visible at ``as_of``."""

        try:
            value = float(amount)
        except (TypeError, ValueError):
            raise FxError("fx_amount_invalid", f"amount {amount!r} is not a number") from None
        if not math.isfinite(value):
            raise FxError("fx_amount_invalid", "amount must be finite")
        base = _code(base, "base")
        quote = _code(quote, "quote")
        cut = _cut(as_of)
        rate, derived = self.rate(base, quote, cut)
        return {
            "amount": value,
            "base": base,
            "quote": quote,
            "as_of": cut.isoformat(),
            "rate_as_of": rate.as_of.isoformat(),
            "rate": rate.rate,
            "derived": derived,
            "converted": value * rate.rate,
            "source": rate.source,
            "raw_hash": rate.raw_hash,
        }

    def history(
        self,
        base: Any,
        quote: Any,
        *,
        before: Optional[Union[str, datetime]] = None,
        limit: int = DEFAULT_HISTORY_LIMIT,
    ) -> list[FxRate]:
        base = _code(base, "base")
        quote = _code(quote, "quote")
        if not 1 <= int(limit) <= MAX_HISTORY_LIMIT:
            raise FxError(
                "fx_limit_invalid",
                f"limit must be between 1 and {MAX_HISTORY_LIMIT}, got {limit!r}",
            )
        cut = None if before is None else _cut(before, "before")
        sql = "SELECT * FROM fx_rate WHERE base = ? AND quote = ?"
        parameters: list[Any] = [base, quote]
        if cut is not None:
            sql += " AND as_of <= ?"
            parameters.append(cut.isoformat())
        sql += " ORDER BY as_of DESC LIMIT ?"
        parameters.append(int(limit))
        with self.store.locked():
            rows = self.store.connection.execute(sql, parameters).fetchall()
        return [self._row(row) for row in rows]
