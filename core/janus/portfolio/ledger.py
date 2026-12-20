"""Append-only paper portfolio ledger (#65).

Events are the only fact; ``state`` is a replay of the events at or before an
explicit ``as_of``. Nothing here talks to a broker, and cash/quantity maths runs
on integer cents so a replay is reproducible rather than merely close.

Every write inserts the event and appends to the tamper-evident audit chain in
one transaction: a failed audit append must not leave an unchained fill behind.
"""

from __future__ import annotations

import hashlib
import json
import math
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterator, Optional
from uuid import uuid4

from ..data.fx import CURRENCY_RULE, FxError, FxRateStore
from ..memory.audit import AuditChain
from ..memory.security_master import SecurityMaster
from ..memory.store import JanusStore

SIDES = ("buy", "sell")
EVENT_KINDS = ("open", "fill", "mark")
MONEY_DECIMALS = 6
WEIGHT_DECIMALS = 12

_CENTS = Decimal("100")


class PortfolioError(ValueError):
    """A portfolio write or read violates the ledger contract."""


class PortfolioNotFound(PortfolioError):
    """No account exists for the given id."""


class PortfolioIntegrityError(PortfolioError):
    """A stored event digest does not recompute from its payload."""


def _aware(value: Any, label: str = "as_of") -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise PortfolioError(f"{label} is not ISO-8601: {value}") from exc
    else:
        raise PortfolioError(f"{label} must be an ISO-8601 string or datetime")
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise PortfolioError(f"{label} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _stamp_text(stamp: datetime) -> str:
    return _aware(stamp).isoformat()


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _digest(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _cents(amount: Decimal) -> int:
    return int((amount * _CENTS).to_integral_value(rounding=ROUND_HALF_UP))


def _money(cents: int) -> float:
    return round(cents / 100.0, MONEY_DECIMALS)


def _report_code(value: Any) -> Optional[str]:
    """Validate an optional report currency with the FX store's code rule."""

    if value is None:
        return None
    if not isinstance(value, str) or not CURRENCY_RULE.fullmatch(value):
        raise FxError(
            "fx_code_invalid",
            f"report_currency {value!r} is not a three-letter uppercase currency code",
        )
    return value


def _rounded(value: float) -> float:
    rounded = round(value, MONEY_DECIMALS)
    return 0.0 if rounded == 0.0 else rounded


@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: int
    avg_cost: float
    mark: Optional[float]
    priced: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "quantity": self.quantity,
            "avg_cost": self.avg_cost,
            "mark": self.mark,
            "priced": self.priced,
        }


@dataclass(frozen=True)
class PortfolioState:
    account_id: str
    currency: str
    as_of: datetime
    cash: float
    positions: dict[str, Position]
    nav: float
    weights: dict[str, float]
    high_water_mark: float
    drawdown: float
    unpriced: tuple[str, ...]
    state_hash: str
    report_currency: Optional[str] = None
    nav_report: Optional[float] = None
    cash_report: Optional[float] = None
    fx_rates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "account_id": self.account_id,
            "currency": self.currency,
            "as_of": self.as_of.isoformat(),
            "cash": self.cash,
            "positions": {
                symbol: position.to_dict()
                for symbol, position in sorted(self.positions.items())
            },
            "nav": self.nav,
            "weights": dict(sorted(self.weights.items())),
            "high_water_mark": self.high_water_mark,
            "drawdown": self.drawdown,
            "unpriced": list(self.unpriced),
            "state_hash": self.state_hash,
        }
        if self.report_currency is not None:
            payload["report_currency"] = self.report_currency
            payload["nav_report"] = self.nav_report
            payload["cash_report"] = self.cash_report
            payload["fx_rates"] = [dict(entry) for entry in self.fx_rates]
        return payload


@dataclass
class _Holding:
    quantity: int = 0
    cost_cents: int = 0
    last_fill_price: Optional[float] = None


class PortfolioLedger:
    """Paper ledger: open an account, record fills and marks, replay state."""

    def __init__(self, store: JanusStore) -> None:
        self.store = store
        self.audit = AuditChain(store)

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------
    def _account(self, account_id: str) -> tuple[str, str]:
        row = self.store.connection.execute(
            "SELECT currency, opened_as_of FROM portfolio_account WHERE id = ?",
            (account_id,),
        ).fetchone()
        if row is None:
            raise PortfolioNotFound(f"unknown portfolio account: {account_id}")
        return str(row["currency"]), str(row["opened_as_of"])

    def _events(self, account_id: str, until: str) -> list[dict[str, Any]]:
        rows = self.store.connection.execute(
            """
            SELECT event_id, seq, kind, as_of, payload, digest
            FROM portfolio_event
            WHERE account_id = ? AND as_of <= ?
            ORDER BY seq
            """,
            (account_id, until),
        ).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(str(row["payload"]))
            record = {
                "account_id": account_id,
                "seq": int(row["seq"]),
                "kind": str(row["kind"]),
                "as_of": str(row["as_of"]),
                "payload": payload,
            }
            if _digest(record) != str(row["digest"]):
                raise PortfolioIntegrityError(
                    f"portfolio event {row['event_id']} digest does not recompute"
                )
            events.append(
                {
                    "event_id": str(row["event_id"]),
                    "seq": int(row["seq"]),
                    "kind": str(row["kind"]),
                    "as_of": str(row["as_of"]),
                    "payload": payload,
                }
            )
        return events

    def state(
        self,
        account_id: str,
        *,
        as_of: datetime,
        report_currency: Optional[str] = None,
    ) -> PortfolioState:
        stamp = _aware(as_of)
        report = _report_code(report_currency)
        currency, opened = self._account(account_id)
        if stamp.isoformat() < opened:
            raise PortfolioError(
                f"as_of {stamp.isoformat()} precedes account opening {opened}"
            )
        if report == currency:
            report = None

        events = self._events(account_id, _stamp_text(stamp))
        if not events or events[0]["kind"] != "open":
            raise PortfolioError(f"portfolio account {account_id} has no open event")

        cash_cents = 0
        holdings: dict[str, _Holding] = {}
        marks: dict[str, float] = {}
        high_water_cents = 0

        for event in events:
            payload = event["payload"]
            kind = event["kind"]
            if kind == "open":
                cash_cents = int(payload["opening_cash_cents"])
                high_water_cents = cash_cents
            elif kind == "fill":
                symbol = str(payload["symbol"])
                quantity = int(payload["quantity"])
                price = Decimal(str(payload["price"]))
                fees = _cents(Decimal(str(payload["fees"])))
                notional = _cents(price * quantity)
                holding = holdings.setdefault(symbol, _Holding())
                if payload["side"] == "buy":
                    cash_cents -= notional + fees
                    holding.quantity += quantity
                    holding.cost_cents += notional + fees
                    holding.last_fill_price = float(payload["price"])
                elif payload["side"] == "sell":
                    if quantity <= 0 or quantity > holding.quantity:
                        raise PortfolioIntegrityError(
                            f"portfolio event {event['event_id']} sells {quantity} "
                            f"{symbol} against a stored holding of "
                            f"{holding.quantity}: the long-only invariant is "
                            f"broken in the ledger"
                        )
                    cash_cents += notional - fees
                    if holding.quantity == quantity:
                        holding.quantity = 0
                        holding.cost_cents = 0
                    else:
                        unit_cents = holding.cost_cents // holding.quantity
                        holding.quantity -= quantity
                        holding.cost_cents -= unit_cents * quantity
                    holding.last_fill_price = float(payload["price"])
                else:
                    raise PortfolioIntegrityError(
                        f"portfolio event {event['event_id']} has side "
                        f"{payload['side']!r}"
                    )
            elif kind == "mark":
                marks[str(payload["symbol"])] = float(payload["price"])
            else:
                raise PortfolioIntegrityError(
                    f"portfolio event {event['event_id']} has kind {kind!r}"
                )
            high_water_cents = max(high_water_cents, self._value_cents(
                cash_cents, holdings, marks
            ))

        nav_cents = self._value_cents(cash_cents, holdings, marks)
        high_water_cents = max(high_water_cents, nav_cents)
        positions: dict[str, Position] = {}
        weights: dict[str, float] = {}
        unpriced: list[str] = []
        for symbol, holding in sorted(holdings.items()):
            if holding.quantity == 0:
                continue
            priced = symbol in marks
            valuation = marks.get(symbol, holding.last_fill_price)
            if valuation is None:  # pragma: no cover - a position needs a fill
                raise PortfolioIntegrityError(f"position {symbol} has no valuation")
            avg_cost = round(
                (holding.cost_cents / 100.0) / holding.quantity, MONEY_DECIMALS
            )
            positions[symbol] = Position(
                symbol=symbol,
                quantity=holding.quantity,
                avg_cost=avg_cost,
                mark=valuation,
                priced=priced,
            )
            if not priced:
                unpriced.append(symbol)
            weights[symbol] = (
                round(
                    (holding.quantity * valuation) / (nav_cents / 100.0),
                    WEIGHT_DECIMALS,
                )
                if nav_cents > 0
                else 0.0
            )

        drawdown = (
            round((high_water_cents - nav_cents) / high_water_cents, WEIGHT_DECIMALS)
            if high_water_cents > 0
            else 0.0
        )
        cash = _money(cash_cents)
        nav = _money(nav_cents)
        high_water_mark = _money(high_water_cents)
        state_payload = {
            "account_id": account_id,
            "currency": currency,
            "as_of": _stamp_text(stamp),
            "cash": cash,
            "positions": {
                symbol: position.to_dict()
                for symbol, position in sorted(positions.items())
            },
            "nav": nav,
            "weights": dict(sorted(weights.items())),
            "high_water_mark": high_water_mark,
            "drawdown": drawdown,
            "unpriced": sorted(unpriced),
        }
        nav_report: Optional[float] = None
        cash_report: Optional[float] = None
        fx_rates: list[dict[str, Any]] = []
        if report is not None:
            nav_report, cash_report, fx_rates = self._report_values(
                account_currency=currency,
                report_currency=report,
                stamp=stamp,
                cash=cash,
                positions=positions,
            )
        return PortfolioState(
            account_id=account_id,
            currency=currency,
            as_of=stamp,
            cash=cash,
            positions=positions,
            nav=nav,
            weights=weights,
            high_water_mark=high_water_mark,
            drawdown=drawdown,
            unpriced=tuple(sorted(unpriced)),
            state_hash=_digest(state_payload),
            report_currency=report,
            nav_report=nav_report,
            cash_report=cash_report,
            fx_rates=fx_rates,
        )

    def _report_values(
        self,
        *,
        account_currency: str,
        report_currency: str,
        stamp: datetime,
        cash: float,
        positions: dict[str, Position],
    ) -> tuple[float, float, list[dict[str, Any]]]:
        fx = FxRateStore(self.store)
        master = SecurityMaster(self.store)
        rates: dict[tuple[str, str], dict[str, Any]] = {}
        cash_value = self._convert_amount(
            fx,
            cash,
            account_currency,
            report_currency,
            stamp,
            "cash",
            rates,
        )
        position_total = 0.0
        for symbol, position in sorted(positions.items()):
            security = master.resolve(symbol, stamp)
            if security is None:
                local_currency = account_currency
            else:
                local_currency = security.currency
                if not isinstance(local_currency, str) or not CURRENCY_RULE.fullmatch(
                    local_currency
                ):
                    raise FxError(
                        "fx_code_invalid",
                        f"position {symbol} currency {local_currency!r} is not a "
                        "three-letter uppercase currency code",
                    )
            if position.mark is None:  # pragma: no cover - a position needs a fill
                raise PortfolioIntegrityError(f"position {symbol} has no valuation")
            local_cents = _cents(Decimal(str(position.mark)) * position.quantity)
            position_total += self._convert_amount(
                fx,
                local_cents / 100.0,
                local_currency,
                report_currency,
                stamp,
                f"position {symbol}",
                rates,
            )
        nav_value = cash_value + position_total
        if not math.isfinite(nav_value):
            raise FxError("fx_amount_invalid", "report NAV is not finite")
        ordered = [dict(rates[key]) for key in sorted(rates)]
        return (
            _rounded(nav_value),
            _rounded(cash_value),
            ordered,
        )

    @staticmethod
    def _convert_amount(
        fx: FxRateStore,
        amount: float,
        source: str,
        report: str,
        stamp: datetime,
        context: str,
        rates: dict[tuple[str, str], dict[str, Any]],
    ) -> float:
        if (
            isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or not math.isfinite(float(amount))
        ):
            raise FxError(
                "fx_amount_invalid",
                f"{context}: amount {amount!r} is not a finite number",
            )
        value = float(amount)
        if source == report:
            return value
        try:
            converted = fx.convert(value, source, report, stamp)
        except FxError as exc:
            raise FxError(exc.code, f"{context}: {exc.detail}") from exc
        converted_value = converted["converted"]
        if not math.isfinite(converted_value):
            raise FxError(
                "fx_amount_invalid",
                f"{context}: converted amount is not finite",
            )
        rates[(converted["base"], converted["quote"])] = {
            "base": converted["base"],
            "quote": converted["quote"],
            "rate": converted["rate"],
            "rate_as_of": converted["rate_as_of"],
        }
        return float(converted_value)

    def history(
        self,
        account_id: str,
        *,
        as_of: datetime,
        report_currency: Optional[str] = None,
    ) -> dict[str, Any]:
        """Replay ``state`` at every event cut up to ``as_of`` plus ``as_of``.

        The cut list is the distinct ``portfolio_event.as_of`` timestamps of
        this account at or before ``as_of`` in ascending time order, followed
        by the terminal ``as_of`` (deduplicated when it equals the last event
        time). Each point is ``self.state(account_id, as_of=cut)``; no calendar
        stepping and no second valuation arithmetic. A point carries the
        ``as_of``, ``nav``, ``cash``, ``high_water_mark``, ``drawdown``,
        ``unpriced`` and ``state_hash`` fields, each equal to the same-named
        field of ``state(account_id, as_of=cut).to_dict()``.

        With a cross-currency ``report_currency`` each point also carries
        ``nav_report`` and ``cash_report`` computed from that cut's visible FX
        and security master, and the envelope adds ``report_currency`` and
        ``fx_rates``; ``history_hash`` covers the points as returned.

        ``history_hash`` is the SHA-256 of the canonical JSON of ``points``
        (``json.dumps(points, sort_keys=True, separators=(",", ":"))``); it
        covers ``points`` only, not the surrounding payload.
        """

        stamp = _aware(as_of)
        report = _report_code(report_currency)
        # state() validates the account and the opening bound before any cut
        # is replayed; a later event never enters because the query stops at
        # the same explicit as_of bound.
        self.state(account_id, as_of=stamp, report_currency=report)
        rows = self.store.connection.execute(
            "SELECT DISTINCT as_of FROM portfolio_event"
            " WHERE account_id = ? AND as_of <= ? ORDER BY as_of",
            (account_id, _stamp_text(stamp)),
        ).fetchall()
        cuts = [_aware(str(row["as_of"])) for row in rows]
        if not cuts or cuts[-1] != stamp:
            cuts.append(stamp)
        points: list[dict[str, Any]] = []
        currency = ""
        report_used: Optional[str] = None
        rates: dict[tuple[str, str, str], dict[str, Any]] = {}
        for cut in cuts:
            state = self.state(account_id, as_of=cut, report_currency=report)
            currency = state.currency
            point = {
                "as_of": state.as_of.isoformat(),
                "nav": state.nav,
                "cash": state.cash,
                "high_water_mark": state.high_water_mark,
                "drawdown": state.drawdown,
                "unpriced": list(state.unpriced),
                "state_hash": state.state_hash,
            }
            if state.report_currency is not None:
                report_used = state.report_currency
                point["nav_report"] = state.nav_report
                point["cash_report"] = state.cash_report
                for entry in state.fx_rates:
                    key = (entry["base"], entry["quote"], entry["rate_as_of"])
                    rates[key] = entry
            points.append(point)
        payload: dict[str, Any] = {
            "account_id": account_id,
            "currency": currency,
            "as_of": stamp.isoformat(),
            "points": points,
            "history_hash": _digest(points),
        }
        if report_used is not None:
            payload["report_currency"] = report_used
            payload["fx_rates"] = [
                dict(rates[key]) for key in sorted(rates)
            ]
        return payload

    @staticmethod
    def _value_cents(
        cash_cents: int,
        holdings: dict[str, _Holding],
        marks: dict[str, float],
    ) -> int:
        total = cash_cents
        for symbol, holding in holdings.items():
            if holding.quantity == 0:
                continue
            price = marks.get(symbol, holding.last_fill_price)
            if price is None:  # pragma: no cover - a position needs a fill
                continue
            total += _cents(Decimal(str(price)) * holding.quantity)
        return total

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------
    def _last_as_of(self, account_id: str) -> Optional[str]:
        row = self.store.connection.execute(
            "SELECT as_of FROM portfolio_event WHERE account_id = ?"
            " ORDER BY seq DESC LIMIT 1",
            (account_id,),
        ).fetchone()
        return None if row is None else str(row["as_of"])

    def _next_seq(self, account_id: str) -> int:
        row = self.store.connection.execute(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM portfolio_event"
            " WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        return int(row["seq"]) + 1

    def _append(
        self,
        account_id: str,
        *,
        kind: str,
        as_of: datetime,
        payload: dict[str, Any],
    ) -> None:
        stamp = _aware(as_of)
        with self.store.locked():
            connection = self.store.connection
            # The caller may already hold the write transaction (record_fill,
            # record_mark): then the guard read and this insert commit together.
            owns_transaction = not connection.in_transaction
            # Allocate the sequence while holding the lock: two writers must not
            # compute the same seq and then race the UNIQUE(account_id, seq).
            record = {
                "account_id": account_id,
                "seq": self._next_seq(account_id),
                "kind": kind,
                "as_of": _stamp_text(stamp),
                "payload": payload,
            }
            event_id = uuid4().hex
            digest = _digest(record)
            if owns_transaction:
                connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    INSERT INTO portfolio_event
                    (event_id, account_id, seq, kind, as_of, payload, digest)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        account_id,
                        record["seq"],
                        kind,
                        record["as_of"],
                        _canonical(payload),
                        digest,
                    ),
                )
                self.audit.append(
                    "portfolio_event",
                    event_id,
                    {
                        "account_id": account_id,
                        "seq": record["seq"],
                        "kind": kind,
                        "event_digest": digest,
                    },
                    recorded_at=stamp,
                    commit=False,
                )
                if owns_transaction:
                    connection.commit()
            except BaseException:
                if owns_transaction:
                    connection.rollback()
                raise

    @contextmanager
    def _write_txn(self) -> Iterator[None]:
        """Hold one ``BEGIN IMMEDIATE`` transaction across read and write.

        The long-only guard reads state and then appends; if that read happened
        outside the write transaction, two writers could both see the same
        holding and both sell it. ``BEGIN IMMEDIATE`` takes SQLite's write lock
        before the guard reads, so a second writer blocks here and re-reads the
        committed state instead of a snapshot the first writer is about to
        change.
        """

        connection = self.store.connection
        owns_transaction = not connection.in_transaction
        if owns_transaction:
            connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if owns_transaction:
                connection.rollback()
            raise
        else:
            if owns_transaction:
                connection.commit()

    def open_account(
        self,
        account_id: str,
        *,
        as_of: datetime,
        opening_cash: float,
        currency: str = "USD",
    ) -> PortfolioState:
        if not isinstance(account_id, str) or not account_id.strip():
            raise PortfolioError("account_id must be a non-empty string")
        if not isinstance(currency, str) or not currency.strip():
            raise PortfolioError("currency must be a non-empty string")
        stamp = _aware(as_of)
        if isinstance(opening_cash, bool) or not isinstance(opening_cash, (int, float)):
            raise PortfolioError("opening_cash must be a number")
        cash = Decimal(str(opening_cash))
        if not cash.is_finite() or cash < 0:
            raise PortfolioError(f"opening_cash must be non-negative, got {opening_cash}")
        cash_cents = _cents(cash)
        with self.store.locked():
            exists = self.store.connection.execute(
                "SELECT 1 FROM portfolio_account WHERE id = ?", (account_id,)
            ).fetchone()
            if exists is not None:
                raise PortfolioError(f"portfolio account already exists: {account_id}")
            opened_at = _stamp_text(stamp)
            event_id = uuid4().hex
            payload = {
                "account_id": account_id,
                "currency": currency.strip(),
                "opening_cash_cents": cash_cents,
            }
            digest = _digest(
                {
                    "account_id": account_id,
                    "seq": 1,
                    "kind": "open",
                    "as_of": opened_at,
                    "payload": payload,
                }
            )
            connection = self.store.connection
            started = not connection.in_transaction
            if started:
                connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    INSERT INTO portfolio_account
                    (id, currency, opened_as_of, opening_cash_cents)
                    VALUES (?, ?, ?, ?)
                    """,
                    (account_id, currency.strip(), opened_at, cash_cents),
                )
                connection.execute(
                    """
                    INSERT INTO portfolio_event
                    (event_id, account_id, seq, kind, as_of, payload, digest)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        account_id,
                        1,
                        "open",
                        opened_at,
                        _canonical(payload),
                        digest,
                    ),
                )
                self.audit.append(
                    "portfolio_event",
                    event_id,
                    {
                        "account_id": account_id,
                        "seq": 1,
                        "kind": "open",
                        "event_digest": digest,
                    },
                    recorded_at=stamp,
                    commit=False,
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return self.state(account_id, as_of=stamp)

    def record_fill(
        self,
        account_id: str,
        *,
        as_of: datetime,
        symbol: str,
        side: str,
        quantity: int,
        price: float,
        fees: float = 0.0,
        source: str,
    ) -> PortfolioState:
        stamp = _aware(as_of)
        if side not in SIDES:
            raise PortfolioError(f"side must be one of {', '.join(SIDES)}, got {side!r}")
        if not isinstance(symbol, str) or not symbol.strip():
            raise PortfolioError("symbol must be a non-empty string")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise PortfolioError(f"quantity must be a positive integer, got {quantity!r}")
        price_value = _positive(price, "price")
        fees_value = _non_negative(fees, "fees")
        if not isinstance(source, str) or not source.strip():
            raise PortfolioError("source must be a non-empty string")

        with self.store.locked(), self._write_txn():
            _, opened = self._account(account_id)
            if stamp.isoformat() < opened:
                raise PortfolioError(
                    f"as_of {stamp.isoformat()} precedes account opening {opened}"
                )
            last = self._last_as_of(account_id)
            if last is not None and _stamp_text(stamp) < last:
                raise PortfolioError(
                    f"as_of {_stamp_text(stamp)} precedes the last event {last}"
                )
            current = self.state(account_id, as_of=stamp)
            held = current.positions.get(symbol)
            if side == "sell":
                available = 0 if held is None else held.quantity
                if quantity > available:
                    raise PortfolioError(
                        f"long-only: sell {quantity} exceeds {symbol} holding "
                        f"of {available}"
                    )
            payload = {
                "symbol": symbol.strip(),
                "side": side,
                "quantity": quantity,
                "price": price_value,
                "fees": fees_value,
                "source": source.strip(),
            }
            self._append(account_id, kind="fill", as_of=stamp, payload=payload)
        return self.state(account_id, as_of=stamp)

    def record_mark(
        self,
        account_id: str,
        *,
        as_of: datetime,
        symbol: str,
        price: float,
        source: str,
    ) -> PortfolioState:
        stamp = _aware(as_of)
        if not isinstance(symbol, str) or not symbol.strip():
            raise PortfolioError("symbol must be a non-empty string")
        price_value = _positive(price, "price")
        if not isinstance(source, str) or not source.strip():
            raise PortfolioError("source must be a non-empty string")
        with self.store.locked(), self._write_txn():
            _, opened = self._account(account_id)
            if stamp.isoformat() < opened:
                raise PortfolioError(
                    f"as_of {stamp.isoformat()} precedes account opening {opened}"
                )
            last = self._last_as_of(account_id)
            if last is not None and _stamp_text(stamp) < last:
                raise PortfolioError(
                    f"as_of {_stamp_text(stamp)} precedes the last event {last}"
                )
            payload = {
                "symbol": symbol.strip(),
                "price": price_value,
                "source": source.strip(),
            }
            self._append(account_id, kind="mark", as_of=stamp, payload=payload)
        return self.state(account_id, as_of=stamp)


def _positive(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PortfolioError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise PortfolioError(f"{field} must be finite, got {value!r}")
    if number <= 0.0:
        raise PortfolioError(f"{field} must be positive, got {number!r}")
    return number


def _non_negative(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PortfolioError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise PortfolioError(f"{field} must be finite, got {value!r}")
    if number < 0.0:
        raise PortfolioError(f"{field} must be non-negative, got {number!r}")
    return number
